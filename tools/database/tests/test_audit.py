"""audit.py 測試：只使用假 schema 與假結果，不需要資料庫或 psycopg。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import audit  # noqa: E402

PRICE = {
    "schema": "public",
    "name": "price",
    "columns": [
        {"name": "date", "type": "date"},
        {"name": "stock_id", "type": "text"},
        {"name": "payload", "type": "bytea"},
    ],
    "primary_key": ["date", "stock_id"],
}


def inv(*tables):
    return {"tables": [copy.deepcopy(t) for t in tables]}


def fake_rows(q, row_count=10):
    kind = q["kind"]
    if kind == "count":
        return [{"row_count": row_count}]
    if kind == "date_range":
        if row_count == 0:
            return [{"min_value": None, "max_value": None, "null_count": 0}]
        return [{"min_value": "2020-01-02", "max_value": "2024-12-31", "null_count": 0}]
    if kind == "pk_nulls":
        return [{"null_%d" % i: 0 for i in range(len(q["column"]))}]
    if kind == "pk_duplicates":
        return [{"duplicate_groups": 0}]
    raise AssertionError(kind)


def fake_results(plan, row_count=10):
    return {
        "queries": [{"id": q["id"], "rows": fake_rows(q, row_count), "error": None}
                    for q in plan["queries"]],
        "expected_plan": plan,
    }


class PlanTests(unittest.TestCase):
    def test_malicious_identifiers_are_quoted(self):
        t = copy.deepcopy(PRICE)
        t["schema"] = 'evil"; DROP SCHEMA public; --'
        t["name"] = 'p"x'
        plan = audit.build_plan(inv(t))
        count = [q for q in plan["queries"] if q["kind"] == "count"][0]
        self.assertEqual(
            count["sql"],
            'SELECT count(*) AS row_count FROM "evil""; DROP SCHEMA public; --"."p""x"',
        )
        for q in plan["queries"]:
            audit.check_sql(q["sql"])  # 引號內的內容不得觸發也不得逃脫

    def test_quote_ident_rejects_nul_and_long(self):
        with self.assertRaises(audit.AuditError):
            audit.quote_ident("a\x00b")
        with self.assertRaises(audit.AuditError):
            audit.quote_ident("x" * 64)

    def test_check_sql_rejects_unsafe(self):
        for sql in ("DELETE FROM x", "SELECT 1; DROP TABLE x", "SELECT pg_read_file(IDENT)",
                    "SELECT 'a'", "SELECT now()", "SELECT 1 -- x"):
            with self.assertRaises(audit.AuditError, msg=sql):
                audit.check_sql(sql)

    def test_only_select_and_bytea_never_selected(self):
        plan = audit.build_plan(inv(PRICE))
        kinds = sorted(q["kind"] for q in plan["queries"])
        self.assertEqual(kinds, ["count", "date_range", "pk_duplicates", "pk_nulls"])
        for q in plan["queries"]:
            self.assertTrue(q["sql"].startswith("SELECT "))
            self.assertNotIn("payload", q["sql"])
        self.assertEqual(plan["tables"][0]["excluded_columns"], ["payload"])

    def test_text_date_without_date_type_is_not_cast(self):
        t = {"schema": "public", "name": "raw", "columns": [
            {"name": "date", "type": "text"}, {"name": "v", "type": "numeric"}]}
        plan = audit.build_plan(inv(t))
        self.assertEqual([q["kind"] for q in plan["queries"]], ["count"])
        self.assertEqual(plan["tables"][0]["unverified_date_columns"], ["date"])
        for q in plan["queries"]:
            self.assertNotIn("::date", q["sql"])
            self.assertNotIn("CAST", q["sql"].upper())

    def test_timestamp_with_precision_detected(self):
        t = {"schema": "s", "name": "t", "columns": [
            {"name": "ts", "type": "timestamp(3) with time zone"}]}
        plan = audit.build_plan(inv(t))
        self.assertIn("date_range", [q["kind"] for q in plan["queries"]])

    def test_non_ordinary_table_rejected(self):
        t = copy.deepcopy(PRICE)
        t["kind"] = "view"
        with self.assertRaises(audit.AuditError):
            audit.build_plan(inv(t))

    def test_same_name_different_schema(self):
        other = copy.deepcopy(PRICE)
        other["schema"] = "archive"
        plan = audit.build_plan(inv(PRICE, other))
        ids = [q["id"] for q in plan["queries"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(plan["queries"]), 8)
        summary = audit.summarize(fake_results(plan))
        self.assertEqual({(t["schema"], t["table"]) for t in summary["tables"]},
                         {("public", "price"), ("archive", "price")})

    def test_duplicate_table_in_inventory_rejected(self):
        with self.assertRaises(audit.AuditError):
            audit.build_plan(inv(PRICE, PRICE))

    def test_ids_are_stable(self):
        a = audit.build_plan(inv(PRICE))
        b = audit.build_plan(inv(PRICE))
        self.assertEqual([q["id"] for q in a["queries"]], [q["id"] for q in b["queries"]])


class SummarizeTests(unittest.TestCase):
    def setUp(self):
        self.plan = audit.build_plan(inv(PRICE))

    def test_happy_path(self):
        s = audit.summarize(fake_results(self.plan))
        self.assertTrue(s["overall_complete"])
        t = s["tables"][0]
        self.assertEqual(t["row_count"], 10)
        self.assertFalse(t["empty"])
        self.assertEqual(t["date_ranges"]["date"]["min"], "2020-01-02")
        self.assertEqual(t["nulls"], {"date": 0, "stock_id": 0})
        self.assertEqual(t["duplicate_groups"], 0)
        self.assertTrue(any("缺日" in c for c in s["caveats"]))

    def test_empty_table_flagged_not_complete(self):
        s = audit.summarize(fake_results(self.plan, row_count=0))
        self.assertTrue(s["queries_complete"])
        self.assertFalse(s["overall_complete"])
        self.assertEqual(s["empty_tables"], ["public.price"])
        self.assertTrue(s["tables"][0]["empty"])

    def test_empty_database_does_not_pass(self):
        summary = audit.summarize(fake_results(audit.build_plan(inv())))
        self.assertTrue(summary["queries_complete"])
        self.assertFalse(summary["overall_complete"])
        self.assertFalse(summary["data_completeness_verified"])

    def test_missing_result(self):
        doc = fake_results(self.plan)
        dropped = doc["queries"].pop()
        s = audit.summarize(doc)
        self.assertFalse(s["overall_complete"])
        self.assertEqual(s["missing_ids"], [dropped["id"]])

    def test_duplicate_result_id(self):
        doc = fake_results(self.plan)
        doc["queries"].append(copy.deepcopy(doc["queries"][0]))
        s = audit.summarize(doc)
        self.assertFalse(s["overall_complete"])
        self.assertEqual(s["duplicate_ids"], [doc["queries"][0]["id"]])

    def test_unknown_result_id(self):
        doc = fake_results(self.plan)
        doc["queries"].append({"id": "q_unknown", "rows": [], "error": None})
        s = audit.summarize(doc)
        self.assertFalse(s["overall_complete"])
        self.assertEqual(s["unknown_ids"], ["q_unknown"])

    def test_query_error(self):
        doc = fake_results(self.plan)
        doc["queries"][0]["error"] = "permission denied"
        doc["queries"][0]["rows"] = []
        s = audit.summarize(doc)
        self.assertFalse(s["overall_complete"])
        self.assertTrue(s["tables"][0]["errors"])

    def test_extra_columns_in_row_rejected(self):
        doc = fake_results(self.plan)
        doc["queries"][0]["rows"][0]["leak"] = "raw data"
        s = audit.summarize(doc)
        self.assertFalse(s["overall_complete"])

    def test_tampered_plan_rejected(self):
        doc = fake_results(self.plan)
        doc["expected_plan"]["queries"][0]["table"] = "other"
        with self.assertRaises(audit.AuditError):
            audit.summarize(doc)

    def test_findings_for_duplicates_and_pk_nulls(self):
        doc = fake_results(self.plan)
        for r, q in zip(doc["queries"], self.plan["queries"]):
            if q["kind"] == "pk_duplicates":
                r["rows"] = [{"duplicate_groups": 3}]
            if q["kind"] == "pk_nulls":
                r["rows"] = [{"null_0": 0, "null_1": 2}]
        summary = audit.summarize(doc)
        self.assertFalse(summary["overall_complete"])
        self.assertTrue(summary["findings_present"])
        t = summary["tables"][0]
        self.assertEqual(t["duplicate_groups"], 3)
        self.assertEqual(t["nulls"]["stock_id"], 2)
        self.assertEqual(len(t["findings"]), 2)


if __name__ == "__main__":
    unittest.main()
