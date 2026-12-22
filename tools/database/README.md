# PostgreSQL 隔離還原：唯讀盤點工具

`audit.py` 只用 Python 3.9+ 標準函式庫。它**不連資料庫、不讀環境變數、不啟動 docker、不執行 SQL**，只做兩件事：

1. `plan`：讀取 schema inventory，產生只含 SELECT 的檢查計畫。
2. `summarize`：讀取呼叫者執行後的結果，彙整成每張表的摘要。

登入憑證、備份與隔離副本（同一映像、`network=none`、不開 ports）都由規劃端在本機處理。初始化用的 env 帳密和實際有效的登入帳密可能不同，所以本工具的任何輸出都**不能**拿來證明哪組帳密有效。

## 用法

```bash
python3 audit.py plan -i inventory.json -o plan.json        # 也可以用 stdin/stdout
python3 audit.py summarize -i results.json -o summary.json
python3 -m unittest discover -s tests
```

結束碼：`0` 正常；`1` summarize 完成但 `overall_complete=false`；`2` 輸入不合法。

## inventory 格式

```json
{"tables":[{"schema":"public","name":"price",
  "columns":[{"name":"date","type":"date"},{"name":"stock_id","type":"text"},{"name":"payload","type":"bytea"}],
  "primary_key":["date","stock_id"]}]}
```

- 只接受 ordinary table。可選的 `kind`/`relkind` 欄位如果出現，必須是 `r`/`table`，否則拒絕處理。inventory 的來源由呼叫者負責。
- 同一個 schema.table 重複出現、欄位重複、PK 欄位不存在、識別字含 NUL 或超過 63 bytes，都會被拒絕。

## 產生的查詢

| kind | 內容 |
|---|---|
| `count` | 每張表精確的 `count(*)` |
| `date_range` | 每個 date/timestamp 欄位的 `min`/`max`（轉成 `::text`）與 NULL 數 |
| `pk_nulls` | 每個 PK 欄位的 NULL 數（結果欄名為 `null_0`、`null_1`…，依 PK 順序） |
| `pk_duplicates` | 重複 PK 的群組數 |

- 識別字一律加雙引號，內嵌的雙引號會加倍；一律使用完整的 `"schema"."table"` 名稱，SQL 不插入任何資料值。
- 每條 SQL 都會再檢查一次：必須以 SELECT 開頭；不能有 `;`、字串常值、註解；不能出現 DDL/DML/DO/COPY/`pg_*` 等關鍵字；函式只允許 `count`/`min`/`max`。
- bytea 欄位一律不選取，列在 `excluded_columns`。PK 含 bytea 時會略過 PK 檢查。
- 沒有 date/timestamp 型欄位、但有名稱含 `date` 的 text 類欄位時，只列進 `unverified_date_columns`，**不做 cast**。
- 每條查詢都有 `id`/`kind`/`schema`/`table`/`column`/`sql`。`id` 是對 `[kind, schema, table, column]` 做 sha256 得到的穩定值。

### 呼叫者執行方式（建議）

每條查詢各自在唯讀交易內執行：

```sql
BEGIN TRANSACTION READ ONLY;
SET LOCAL search_path TO pg_catalog;
-- 執行 plan 裡的一條 sql
ROLLBACK;
```

## 結果格式（summarize 輸入）

```json
{"queries":[{"id":"q_...","rows":[{"row_count":123}],"error":null}],
 "expected_plan": { ...plan 的完整輸出... }}
```

- 會用 kind/schema/table/column 重新算出 expected_plan 的 id，被竄改就拒絕處理。
- 結果有未知 id、重複 id（重複的結果全部不採用）、缺少結果、`error` 不為 null、列數不是 1、欄位和預期不完全相同（多出欄位也算），都會讓 `overall_complete=false`。
- 輸出每張表的 `row_count`、`empty`、`date_ranges`、`duplicate_groups`、`nulls`、`findings`、`errors`。
- 空表會標成 `empty: true`，並列入 `empty_tables`。此時就算查詢都成功（`queries_complete=true`），`overall_complete` 仍然是 false。

## 重要限制

- **日期 min/max 只是範圍的兩端，不代表中間沒有缺日，也不證明交易日曆完整。**
- 本工具不讀原始資料列，也不處理 pickle 或 bytea 內容。
- 除了呼叫者提供的 inventory，本工具不驗證 view/function 是否存在或安全；不要把 view 放進 inventory。

## 審查補充

Codex 補上兩項驗收：沒有任何表的資料庫，以及出現重複鍵／PK NULL 的結果，都不能讓 `overall_complete` 成功。`data_completeness_verified` 固定為 false；此工具沒有驗證交易日曆、來源公告及逐日資料覆蓋，不能把查詢完成視為資料完整。
