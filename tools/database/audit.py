#!/usr/bin/env python3
"""PostgreSQL 隔離還原驗證：唯讀盤點計畫產生與結果彙整（僅用 stdlib，Python 3.9+）。

本工具不連線資料庫、不讀環境變數、不啟動容器，也不執行任何 SQL。
  plan       讀取 schema inventory JSON，輸出只含 SELECT 的查詢計畫
  summarize  讀取呼叫者回傳的查詢結果與 expected_plan，輸出逐表摘要
"""
import argparse
import hashlib
import json
import re
import sys

PLAN_VERSION = 1
MAX_IDENT_BYTES = 63  # PostgreSQL NAMEDATALEN-1；更長的名稱會被截斷，因此直接拒絕

DATE_TYPES = {
    "date",
    "timestamp",
    "timestamptz",
    "timestamp without time zone",
    "timestamp with time zone",
}
TEXT_TYPES = {"text", "varchar", "character varying", "char", "character", "bpchar", "citext"}
BINARY_TYPES = {"bytea"}
ORDINARY_KINDS = {"r", "table", "ordinary", "ordinary table", "base table"}
KINDS = ("count", "date_range", "pk_nulls", "pk_duplicates")

CAVEATS = [
    "日期 min/max 只代表範圍端點，不代表中間沒有缺日，也不證明交易日曆完整。",
    "空表會明確標記為 empty，不視為資料完整；overall_complete 也會是 false。",
    "inventory 只能包含 ordinary table（relkind='r'），來源由呼叫者負責；view/function 不會被查詢。",
    "text 型日期欄位只列為未驗證，不做 cast；bytea 欄位一律不選取。",
]
SESSION_GUIDANCE = [
    "每條查詢由呼叫者在唯讀交易中執行：BEGIN TRANSACTION READ ONLY;",
    "建議在交易內執行 SET LOCAL search_path TO pg_catalog;（查詢一律使用完整的 schema.table 名稱）",
    "取得結果後 ROLLBACK；不要把原始資料列放進結果檔。",
]


class AuditError(ValueError):
    """輸入不合法或違反安全規則。"""


# --------------------------------------------------------------------------- 識別字與 SQL 安全

def quote_ident(name):
    """以雙引號引用識別字，內嵌的雙引號會加倍。"""
    if not isinstance(name, str) or not name:
        raise AuditError("識別字必須是非空字串")
    if "\x00" in name:
        raise AuditError("識別字不可包含 NUL")
    if len(name.encode("utf-8")) > MAX_IDENT_BYTES:
        raise AuditError("識別字超過 63 bytes（PostgreSQL 會截斷）：%r" % name[:80])
    return '"' + name.replace('"', '""') + '"'


def qualified(schema, table):
    return quote_ident(schema) + "." + quote_ident(table)


_QIDENT = re.compile(r'"(?:[^"]|"")*"')
_FORBIDDEN = re.compile(
    r"\b(?:do|copy|insert|update|delete|merge|create|alter|drop|truncate|grant|revoke|"
    r"call|execute|prepare|set|reset|lock|vacuum|analyze|into|union|"
    r"pg_\w+|lo_\w+|dblink\w*)\b",
    re.IGNORECASE,
)
_CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_ALLOWED_CALLS = {"count", "min", "max", "filter", "from"}


def check_sql(sql):
    """縱深防禦：確認產生的 SQL 只是一條使用允許函式的 SELECT。"""
    body = _QIDENT.sub("IDENT", sql)
    if not body.startswith("SELECT "):
        raise AuditError("只允許 SELECT")
    for bad in (";", "'", "$", "--", "/*", '"', "\\"):
        if bad in body:
            raise AuditError("SQL 含禁止字元 %r" % bad)
    m = _FORBIDDEN.search(body)
    if m:
        raise AuditError("SQL 含禁止關鍵字 %r" % m.group(0))
    for fn in _CALL.findall(body):
        if fn.lower() not in _ALLOWED_CALLS:
            raise AuditError("SQL 含不允許的函式呼叫 %r" % fn)
    return sql


def normalize_type(type_name):
    t = re.sub(r"\s+", " ", type_name.strip().lower())
    t = re.sub(r"\(\s*\d+(\s*,\s*\d+)?\s*\)", "", t)  # 去掉長度與精度，例如 timestamp(3)
    return re.sub(r"\s+", " ", t).strip()


def query_id(kind, schema, table, column):
    key = json.dumps([kind, schema, table, column], ensure_ascii=False, separators=(",", ":"))
    return "q_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


# --------------------------------------------------------------------------- plan

def _require_str(value, what):
    if not isinstance(value, str) or not value:
        raise AuditError("%s 必須是非空字串" % what)
    return value


def _validate_table(t):
    if not isinstance(t, dict):
        raise AuditError("每個 table 都必須是 object")
    schema = _require_str(t.get("schema"), "schema")
    name = _require_str(t.get("name"), "table name")
    label = "%s.%s" % (schema, name)
    kind = t.get("kind", t.get("relkind"))
    if kind is not None and str(kind).strip().lower() not in ORDINARY_KINDS:
        raise AuditError("%s 不是 ordinary table（kind=%r），拒絕處理" % (label, kind))
    cols = t.get("columns")
    if not isinstance(cols, list):
        raise AuditError("%s 的 columns 必須是 list" % label)
    columns, seen = [], set()
    for c in cols:
        if not isinstance(c, dict):
            raise AuditError("%s 的 column 必須是 object" % label)
        cname = _require_str(c.get("name"), "column name")
        ctype = _require_str(c.get("type"), "%s.%s 的 type" % (label, cname))
        if cname in seen:
            raise AuditError("%s 有重複欄位 %r" % (label, cname))
        seen.add(cname)
        quote_ident(cname)
        columns.append((cname, normalize_type(ctype)))
    pk = t.get("primary_key") or []
    if not isinstance(pk, list) or not all(isinstance(p, str) and p for p in pk):
        raise AuditError("%s 的 primary_key 必須是字串 list" % label)
    if len(set(pk)) != len(pk):
        raise AuditError("%s 的 primary_key 有重複欄位" % label)
    missing = [p for p in pk if p not in seen]
    if missing:
        raise AuditError("%s 的 primary_key 欄位不存在：%r" % (label, missing))
    quote_ident(schema)
    quote_ident(name)
    return schema, name, columns, pk


def _query(kind, schema, table, column, sql):
    return {
        "id": query_id(kind, schema, table, column),
        "kind": kind,
        "schema": schema,
        "table": table,
        "column": column,
        "sql": check_sql(sql),
    }


def build_plan(inventory):
    if not isinstance(inventory, dict) or not isinstance(inventory.get("tables"), list):
        raise AuditError('inventory 必須是 {"tables": [...]}')
    queries, tables, seen = [], [], set()
    for raw in inventory["tables"]:
        schema, name, columns, pk = _validate_table(raw)
        if (schema, name) in seen:
            raise AuditError("inventory 重複列出 %s.%s" % (schema, name))
        seen.add((schema, name))
        fq = qualified(schema, name)
        types = dict(columns)

        queries.append(_query("count", schema, name, None, "SELECT count(*) AS row_count FROM %s" % fq))

        date_cols = [c for c, t in columns if t in DATE_TYPES]
        for c in date_cols:
            qc = quote_ident(c)
            sql = ("SELECT min(%s)::text AS min_value, max(%s)::text AS max_value, "
                   "count(*) FILTER (WHERE %s IS NULL) AS null_count FROM %s" % (qc, qc, qc, fq))
            queries.append(_query("date_range", schema, name, c, sql))

        unverified = []
        if not date_cols:
            unverified = [c for c, t in columns if t in TEXT_TYPES and "date" in c.lower()]
        excluded = [c for c, t in columns if t in BINARY_TYPES]
        notes = []
        if unverified:
            notes.append("沒有 date/timestamp 型欄位；text 日期欄位未驗證且不做 cast")

        if pk and any(types[p] in BINARY_TYPES for p in pk):
            notes.append("primary key 含 bytea 欄位；略過 PK 檢查以免讀取 bytea")
        elif pk:
            qpk = [quote_ident(p) for p in pk]
            parts = ", ".join("count(*) FILTER (WHERE %s IS NULL) AS null_%d" % (q, i)
                              for i, q in enumerate(qpk))
            queries.append(_query("pk_nulls", schema, name, list(pk), "SELECT %s FROM %s" % (parts, fq)))
            sql = ("SELECT count(*) AS duplicate_groups FROM (SELECT 1 FROM %s GROUP BY %s "
                   "HAVING count(*) > 1) AS dup_groups" % (fq, ", ".join(qpk)))
            queries.append(_query("pk_duplicates", schema, name, list(pk), sql))
        else:
            notes.append("inventory 沒有提供 primary key；未做重複鍵檢查")

        tables.append({
            "schema": schema,
            "table": name,
            "date_columns": date_cols,
            "unverified_date_columns": unverified,
            "excluded_columns": excluded,
            "primary_key": list(pk),
            "notes": notes,
        })
    return {
        "plan_version": PLAN_VERSION,
        "read_only": True,
        "session_guidance": SESSION_GUIDANCE,
        "caveats": CAVEATS,
        "tables": tables,
        "queries": queries,
    }


# --------------------------------------------------------------------------- summarize

def _int(value, what):
    if isinstance(value, bool):
        raise AuditError("%s 不是整數" % what)
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if not isinstance(value, int) or value < 0:
        raise AuditError("%s 必須是非負整數" % what)
    return value


def _single_row(result, keys):
    rows = result.get("rows")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise AuditError("rows 必須剛好包含一列 object")
    row = rows[0]
    if set(row) != set(keys):
        raise AuditError("結果欄位不符：預期 %s，實際 %s" % (sorted(keys), sorted(row)))
    return row


def _validate_plan(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get("queries"), list) \
            or not isinstance(plan.get("tables"), list):
        raise AuditError("expected_plan 格式不正確")
    tables = {}
    for t in plan["tables"]:
        if not isinstance(t, dict):
            raise AuditError("expected_plan.tables 格式不正確")
        key = (_require_str(t.get("schema"), "schema"), _require_str(t.get("table"), "table"))
        if key in tables:
            raise AuditError("expected_plan 重複列出 table %s.%s" % key)
        tables[key] = t
    expected, counts = {}, {}
    for q in plan["queries"]:
        if not isinstance(q, dict) or q.get("kind") not in KINDS:
            raise AuditError("expected_plan 含不合法的 query")
        if q.get("id") != query_id(q["kind"], q.get("schema"), q.get("table"), q.get("column")):
            raise AuditError("expected_plan query id 與內容不符：%r" % q.get("id"))
        if q["id"] in expected:
            raise AuditError("expected_plan 有重複 id %r" % q["id"])
        key = (q["schema"], q["table"])
        if key not in tables:
            raise AuditError("query %r 指向 plan 未列出的 table" % q["id"])
        if q["kind"] == "count":
            counts[key] = counts.get(key, 0) + 1
        expected[q["id"]] = q
    for key in tables:
        if counts.get(key) != 1:
            raise AuditError("%s.%s 必須剛好有一條 count 查詢" % key)
    return tables, expected


def summarize(doc):
    if not isinstance(doc, dict):
        raise AuditError("輸入必須是 object")
    tables_meta, expected = _validate_plan(doc.get("expected_plan"))
    results = doc.get("queries")
    if not isinstance(results, list):
        raise AuditError("queries 必須是 list")

    global_errors, by_id = [], {}
    duplicate_ids, unknown_ids = set(), set()
    for r in results:
        rid = r.get("id") if isinstance(r, dict) else None
        if not isinstance(rid, str):
            global_errors.append("結果項目格式錯誤或缺少 id")
            continue
        if rid not in expected:
            unknown_ids.add(rid)
            continue
        if rid in by_id or rid in duplicate_ids:
            duplicate_ids.add(rid)
            by_id.pop(rid, None)  # 重複的結果有歧義，全部不採用
            continue
        by_id[rid] = r
    for rid in sorted(unknown_ids):
        global_errors.append("未知的 query id：%s" % rid)
    for rid in sorted(duplicate_ids):
        global_errors.append("重複的 query id：%s" % rid)
    missing_ids = sorted(i for i in expected if i not in by_id and i not in duplicate_ids)

    summary = {}
    for key, meta in tables_meta.items():
        summary[key] = {
            "schema": key[0],
            "table": key[1],
            "row_count": None,
            "empty": None,
            "date_ranges": {},
            "duplicate_groups": None,
            "nulls": {},
            "unverified_date_columns": list(meta.get("unverified_date_columns") or []),
            "excluded_columns": list(meta.get("excluded_columns") or []),
            "notes": list(meta.get("notes") or []),
            "findings": [],
            "errors": [],
        }

    for qid, q in expected.items():
        t = summary[(q["schema"], q["table"])]
        label = "%s(%s)" % (q["kind"], q["column"]) if q["column"] is not None else q["kind"]
        if qid in duplicate_ids:
            t["errors"].append("%s：結果 id 重複，不採用" % label)
            continue
        r = by_id.get(qid)
        if r is None:
            t["errors"].append("%s：缺少查詢結果" % label)
            continue
        if r.get("error") is not None:
            t["errors"].append("%s：查詢錯誤：%s" % (label, str(r["error"])[:200]))
            continue
        try:
            if q["kind"] == "count":
                row = _single_row(r, ["row_count"])
                t["row_count"] = _int(row["row_count"], "row_count")
                t["empty"] = t["row_count"] == 0
            elif q["kind"] == "date_range":
                row = _single_row(r, ["min_value", "max_value", "null_count"])
                for k in ("min_value", "max_value"):
                    if row[k] is not None and not isinstance(row[k], str):
                        raise AuditError("%s 必須是字串或 null" % k)
                t["date_ranges"][q["column"]] = {
                    "min": row["min_value"],
                    "max": row["max_value"],
                    "null_count": _int(row["null_count"], "null_count"),
                }
            elif q["kind"] == "pk_nulls":
                cols = q["column"]
                row = _single_row(r, ["null_%d" % i for i in range(len(cols))])
                for i, c in enumerate(cols):
                    n = _int(row["null_%d" % i], "null_%d" % i)
                    t["nulls"][c] = n
                    if n:
                        t["findings"].append("PK 欄位 %s 有 %d 個 NULL" % (c, n))
            elif q["kind"] == "pk_duplicates":
                row = _single_row(r, ["duplicate_groups"])
                t["duplicate_groups"] = _int(row["duplicate_groups"], "duplicate_groups")
                if t["duplicate_groups"]:
                    t["findings"].append("有 %d 組重複的 primary key" % t["duplicate_groups"])
        except AuditError as e:
            t["errors"].append("%s：%s" % (label, e))

    out_tables, empty_tables = [], []
    for t in summary.values():
        t["queries_complete"] = not t["errors"]
        if t["empty"]:
            t["notes"].append("空表：沒有資料可驗證，不代表資料完整")
            empty_tables.append("%s.%s" % (t["schema"], t["table"]))
        out_tables.append(t)

    queries_complete = not global_errors and all(t["queries_complete"] for t in out_tables)
    findings_present = any(t["findings"] for t in out_tables)
    return {
        "overall_complete": queries_complete and bool(out_tables) and not empty_tables and not findings_present,
        "queries_complete": queries_complete,
        "findings_present": findings_present,
        "data_completeness_verified": False,
        "empty_tables": empty_tables,
        "missing_ids": missing_ids,
        "unknown_ids": sorted(unknown_ids),
        "duplicate_ids": sorted(duplicate_ids),
        "errors": global_errors,
        "tables": out_tables,
        "caveats": CAVEATS,
    }


# --------------------------------------------------------------------------- CLI

def _no_dup_keys(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise AuditError("JSON 含重複鍵 %r" % k)
        obj[k] = v
    return obj


def _reject_constant(name):
    raise AuditError("JSON 不允許 %s" % name)


def load_json(text):
    return json.loads(text, object_pairs_hook=_no_dup_keys, parse_constant=_reject_constant)


def _read(path):
    if path == "-":
        return sys.stdin.read()
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _write(obj, path):
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    if path == "-":
        sys.stdout.write(text)
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def main(argv=None):
    p = argparse.ArgumentParser(description="PostgreSQL 唯讀盤點計畫與結果彙整（不連 DB）")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, help_text in (("plan", "inventory -> 查詢計畫"), ("summarize", "結果 -> 摘要")):
        s = sub.add_parser(name, help=help_text)
        s.add_argument("-i", "--input", default="-", help="輸入 JSON 檔（預設 stdin）")
        s.add_argument("-o", "--output", default="-", help="輸出 JSON 檔（預設 stdout）")
    args = p.parse_args(argv)
    try:
        doc = load_json(_read(args.input))
        out = build_plan(doc) if args.cmd == "plan" else summarize(doc)
    except (AuditError, ValueError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 2
    _write(out, args.output)
    if args.cmd == "summarize" and not out["overall_complete"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
