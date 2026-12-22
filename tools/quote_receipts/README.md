# 行情收據與受控版本提交（receipts.py）

本模組在既有、hash 固定的 `ingestion.py` 之上，為「單一來源日期、已解析的雙市場價格批次」提供：

- 可重試辨識：同一 `event_id` 與完全相同內容重送時，只讀取既有收據並回傳 `already_applied`，不寫入任何資料。
- 受控版本序列：每個來源日期一個 head，新版本必須明確指向目前 head 且 `revision = head + 1`。
- 價格 upsert、收據、head 更新在**同一交易**內一次 commit。

> **Codex後續驗收通過：** 固定Python3.11.16／psycopg2 2.9.13中64項單元、PG17.12的22項核心交易、21項schema／狀態、3組真實並行及六份封存來源6228列全部通過。價格／收據／head原子回滾、舊批次重試與commit回應遺失均有獨立證據。完整驗收（本機紀錄）。

`ingestion.py` 未修改，預期 sha256 為 `150049c81af18d760817ecff864d59a70fcabfd424d703d2118906a3dea4fedf`（由整合 launcher 核對）。

## 公用 API

| 名稱 | 說明 |
|---|---|
| `prepare_event(event, rows)` | 只驗證與標準化，不連線。回傳 `{'metadata', 'payload_sha256', 'submitted'}`。 |
| `initialize_receipts(connect)` | 建立或驗證 `stock_ingest` schema 與兩個專用表。回傳 `{'schema_created': bool, 'tables_created': [排序後的全名]}`。 |
| `submit_event(connect, event, rows)` | 在單一新連線、單一交易內提交。 |
| `InputError` | 即 `ingestion.InputError`；一律在 connect 前拋出。 |
| `EventConflict` | 繼承 `ingestion.IngestionError`；`.kind` 為 `'event_id_reused'` 或 `'stale_or_missing_parent'`。 |
| `SchemaMismatch` | 本模組自有類別（繼承 `IngestionError`，**不是** `ingestion.SchemaMismatch`），訊息固定為 `schema mismatch in stock_ingest[.表名]: 類別`。 |
| `DatabaseFailure` | 即 `ingestion.DatabaseFailure`。 |

`connect` 必須是「每次呼叫回傳一個新連線」的 callable。匯入本模組不讀環境變數、檔案或 DB，不建立連線，任何操作都不會自動重試。

## 輸入規則摘要

- `event` 必須是精確的 `dict`，恰有九欄：`event_id, source_date, revision, parent_event_id, observed_at, parser_profile, universe_sha256, twse_sha256, tpex_sha256`。
- `event_id`／`parent_event_id`：標準小寫 UUID 字串（`str(uuid.UUID(x)) == x`），不限 UUID version；parent 可為 `None`。
- `revision`：精確 `int`（非 bool），1..2147483647。revision 1 時 parent 必須為 `None`；其他 revision 的 parent 必須存在且不等於 `event_id`。
- `source_date`：精確 `datetime.date`（不接受 `datetime`）。
- `observed_at`：精確 `datetime.datetime`，`tzinfo` 必須是 `datetime.timezone` 且 offset 為 0；標準化成 `YYYY-MM-DDTHH:MM:SS.ffffffZ`。不和 `source_date` 比較（允許歷史回補）。
- `parser_profile` 恰為 `'quote-csv-profile/1'`；三個 sha256 為精確 `str`、64 個小寫十六進位字元。
- `rows`：精確 `list` 或 `tuple`，1..10000 列；每列日期必須等於 `source_date`，`values` 恰為九個價格欄 `open, high, low, close, volume, tick_number, total_price, last_buy, last_sell`，不得為 `None`，只接受 builtin `int`/`float`（非 bool）。
  - 所有數值須為非負有限值，或 NaN；NaN 只允許 OHLC、`last_buy`、`last_sell`。
  - `volume`、`tick_number` 為非負整數且 ≤ 2**53；以原始 `int` 作精確界限檢查，不用已捨入的 float 判定（`ingestion._validate_rows` 的轉換發生在此檢查之前，但檢查使用原值，因此 `2**53 + 1`＝`9007199254740993` 會被拒絕而非捨入成 `2**53`）。
  - `total_price` 不得為 NaN。`-0.0` 被保留並視為非負。

### Canonical digest（`quote-event-payload/1`）

```
{"schema":"quote-event-payload/1","metadata":{...標準化 metadata...},
 "fields":[九個價格欄],
 "rows":[[stock_id, "YYYY-MM-DD", [value_token, ...]], ...]}   # 依 stock_id 排序
```

有限值 token 為 `float.hex()`，NaN 恰為 `'nan'`（不含 JSON NaN）。以 `json.dumps(sort_keys=True, ensure_ascii=True, separators=(',',':'), allow_nan=False)` 編碼為 UTF-8 後取 SHA-256。dict 鍵順序與 rows 順序不影響 digest；`+0.0`／`-0.0` 會影響；NaN 的 payload／sign 不區分。metadata 納入 digest，因此同一 id 的任何 metadata 或有效數值差異都會衝突。

## 專用資料表（schema `stock_ingest`）

收據與 head 建在專用 schema `stock_ingest`，建表不改 `public` 表結構；但 `submit_event` 仍會對 `public.s_<id>` 的價格欄執行 upsert（寫入資料）。本模組尚未部署到原庫。

`stock_ingest.quote_receipts_v1`

| 欄位 | 型別 | NULL |
|---|---|---|
| `event_id` | `uuid`（PRIMARY KEY） | NOT NULL |
| `source_date` | `date` | NOT NULL |
| `revision` | `integer` | NOT NULL |
| `parent_event_id` | `uuid` | NULL |
| `payload_sha256` | `text COLLATE "C"` | NOT NULL |
| `metadata` | `jsonb`（完整標準化 metadata） | NOT NULL |
| `submitted` | `integer` | NOT NULL |
| `changed` | `integer` | NOT NULL |

另有 `UNIQUE (source_date, revision)`。

`stock_ingest.quote_heads_v1`

| 欄位 | 型別 | NULL |
|---|---|---|
| `source_date` | `date`（PRIMARY KEY） | NOT NULL |
| `event_id` | `uuid`（UNIQUE） | NOT NULL |
| `revision` | `integer` | NOT NULL |

無 serial、default、server 時間、FK、CHECK、RLS、trigger、rule、繼承、分割、generated、identity。`initialize_receipts` 只會 CREATE 缺少的 schema／表；既有表依 catalog 精確驗證（欄名、順序、型別 oid、typmod、NOT NULL、default、collation、PK/UNIQUE 欄位集合、非 deferrable、無額外約束；索引只允許上述約束背後的 valid/ready/immediate unique 索引，無 expression、predicate、`NULLS NOT DISTINCT`、`INCLUDE`）。若只有一表存在，先驗證它再建立缺表；任何不符整個交易回滾。絕不 ALTER／DROP／自動修復。schema 內其他物件不檢查也不刪除。

## submit_event 交易流程

1. connect 前：完成全部驗證、canonical digest 與 `ingestion._plan_statements` SQL 規劃。
2. `ingestion._run_transaction` 開新連線、`SET LOCAL search_path TO pg_catalog, pg_temp`；work 第一行 `SET TRANSACTION ISOLATION LEVEL READ COMMITTED`，再取 `pg_advisory_xact_lock(0x53544F434B455654)`（"STOCKEVT"）。
3. 驗證兩個專用表；未初始化直接 `SchemaMismatch`（不會偷偷建表）。
4. 以 `event_id` 查收據：
   - 存在：先檢查收據內部一致性（`submitted > 0`、`0 <= changed <= submitted`、metadata 與欄位一致等），再比對 payload hash、metadata、submitted；不同則 `EventConflict('event_id_reused')`。相同則**不執行任何 INSERT/UPDATE/DELETE**，讀取並驗證該日 head 後回傳 `already_applied`（即使 head 已較新也不覆寫）。
   - 不存在：讀取並驗證該日 head。無 head 只接受 revision 1 且 parent 為 `None`；有 head 只接受 `revision = head.revision + 1` 且 `parent = head.event_id`，否則 `EventConflict('stale_or_missing_parent')`。
5. 同一 cursor 執行價格 upsert（累計 `changed` 並核對 rowcount 界限）→ 插入收據 → upsert head（以舊 head 值為條件）→ 單次 commit。不呼叫 `ingestion.write_batch`。缺股票表（`public.s_<id>`）時整筆回滾，不自動 bootstrap。

head 每次讀取都核對：head 的 `event_id` 對應存在的收據、日期與 revision 一致、且為該日最大 revision；dangling 或矛盾的 head、或有收據卻無 head，都以 `SchemaMismatch` 拒絕，不會被當成「沒有 head」重建。

回傳欄位固定：`status`（`'applied'`／`'already_applied'`）、`event_id`、`source_date`（ISO）、`revision`、`payload_sha256`、`submitted`、`changed`（本次新寫入的變更數，重試為 0）、`original_changed`（收據中的 changed）、`head_event_id`、`head_revision`、`is_current_head`。不含目前時間，重試結果可確定。

## 限制與注意事項（請務必閱讀）

- **parent／revision 只是本機接收／核准順序**，不代表交易所公告或真實修訂順序。
- **`observed_at` 只是呼叫端宣稱的觀測時間**，不是公告時間或任何證據；本模組不推導排序，也不和 `source_date` 比較。
- **各 sha256 沒有認證效果**：只是呼叫端提供並被記錄、納入 digest 的值，未驗證來源原文、未簽章；也不把來源 hash 當作事件唯一鍵（新觀測即使內容相同也可是新事件）。
- **舊 writer 與直接 SQL 會繞過保護**：STOCKEVT advisory lock 只序列化遵守本 API 的 writer。`ingestion.bootstrap` 取的是另一把 advisory lock（STOCKING），`ingestion.write_batch` 完全不取 advisory lock；兩者都不遵守 STOCKEVT，因此都可繞過本協定。第三方直接改價格或改收據也無法防範。這不是存取控制，本模組**不提供外部 writer 防護**。
- **未保存逐版本價格**：收據只存標準化 metadata、payload hash 與列數，無法由收據重建歷史行情；原始 response 必須另行保存。價格表仍是部分欄 upsert，覆寫後舊值不保留。
- **scope 變更不刪舊股票**：未出現在新版本 universe 的股票不會被刪除或清空；也不更新 `date.done`、`pe_date.done`、`stock_name`。
- **不能自行重編 event_id 重試**：若 commit 失敗（`DatabaseFailure`，結果可能未知），必須以**完全相同**的 event（相同 `event_id` 與內容）重送，才能辨識「其實已提交」。換新 id 重送會被視為新版本（若 parent 已過期則被拒）。本模組不自動重試。
- **lock 容量（`max_locks_per_transaction`）**：一次提交會在同一交易內 upsert 該事件涉及的所有 `public.s_<id>` 表（上限 10000 列），每個表至少鎖住表本身與其索引，所需 relation lock 隨列數成長。PostgreSQL 共享 lock 表容量約為 `max_locks_per_transaction × (max_connections + max_prepared_transactions)`；不足時會出現 `out of shared memory`（以 `DatabaseFailure` 回報，整筆回滾）。多表交易所需容量必須依實際負載驗證。參考資料：6228 是三個不同來源日的總列數，不是單日股票數，也不是單次提交量；六份來源檔每日合計分別為 1960／2110／2158 列，既有 StageI 已在真實 PG17（`max_connections=20`、`max_locks_per_transaction=512`）通過單日 2158 列。本階段也已完成上述三個日批次的完整來源收據驗收。本模組不修改 server 設定。
- 重試路徑雖不寫入，仍會 commit（唯讀交易）；該 commit 失敗也會得到 `DatabaseFailure`。
- 收據或 head 的資料損壞也以 `SchemaMismatch` 回報（類別如 `inconsistent receipt row`、`head inconsistent with receipts`），訊息只指 `stock_ingest` 專用表。
- 未檢查 schema 擁有者與權限；任何 trigger（含 FK 產生的 internal trigger，例如他表 FK 參照本表）都會被拒絕。

## 依賴 ingestion 私人 API 的耦合（風險）

`ingestion.py` hash 固定，但以下私人 API 若未來版本變動，本模組會失效或行為改變：

| 私人 API | 依賴的行為 |
|---|---|
| `ingestion._require_callable(connect)` | 非 callable 時拋 `InputError`。 |
| `ingestion._validate_rows(rows)` | 驗證列結構、stock_id、日期型別、int/float/None 型別、拒絕 inf／溢位、重複 (stock_id, date)；回傳依 (stock_id, date) 排序的 `(stock_id, date, columns, converted_values)`，`columns` 依 `FIELD_NAMES` 順序。其上限 100000 列，本模組先以 10000 列限制。 |
| `ingestion._plan_statements(prepared)` | 產生 `(query, params, row_count)`；目標為 `public.s_<id>`、`float8` cast 保留 `-0.0`、以 `float8send` 比較使相同值為 no-op；每列 params 為 1 個日期 + 欄位值。 |
| `ingestion._run_transaction(connect, work)` | 新連線、`autocommit=False`、先執行 `SET LOCAL search_path TO pg_catalog, pg_temp`、work 拋出的 `IngestionError` 原樣上拋、其他例外轉為不帶 cause/context 的 `DatabaseFailure`、commit 失敗訊息；失敗時嘗試 rollback，無論成敗都關閉 cursor／connection。成功路徑只 commit；commit 回應失敗時交易可能已在 server 成功，此時 rollback 無法撤銷已 commit 的內容。間接依賴 `_open_connection`、`_rollback_quietly`、`_close_quietly`、`_describe_failure`。 |
| `ingestion._SQL_SEARCH_PATH` | 僅測試使用，用來核對語句順序。 |

公開符號依賴：`FIELD_NAMES`（前 9 欄即價格欄）、`IngestionError`、`InputError`、`DatabaseFailure`、`ConnectionFailure`（連線失敗時由 `_run_transaction` 拋出）。

## 規格備註／可能衝突（未自行擴大範圍）

- 規格允許損壞狀態用「SchemaMismatch 或固定狀態錯誤」；本實作統一用 `SchemaMismatch`，雖然部分情況是資料損壞而非結構錯誤。
- `volume`／`tick_number` 的 `-0.0` 視為「非負整數」而接受並保留；若需拒絕請另行定義。
- 非整數欄位（如 `open`）的超大 `int`（未溢位）會依 `ingestion` 行為轉為最接近的 float。
- 單元測試的「手算」digest 案例比對的是手寫 canonical JSON 字串的 SHA-256（`hashlib.sha256(expected)`）；因不能執行程式，未在測試中硬寫十六進位 digest 值。建議 Codex 首次執行後把實際 hex 值固定進測試。
- planning 中的重試、真實並行與commit回應遺失情境，已由Codex完成真實PG隔離驗收；故障以真實連線外包覆層注入，不是實體網路故障測試。

## 簡短合成示例

```python
import datetime
import ingestion
import receipts

def connect():
    # 由呼叫端提供連線設定 mapping（不要寫死憑證）。
    return ingestion.connect_from_env(env_mapping)

receipts.initialize_receipts(connect)

utc = datetime.timezone.utc
day = datetime.date(2024, 1, 2)
event = {
    "event_id": "12345678-1234-5678-9abc-def012345678",
    "source_date": day,
    "revision": 1,
    "parent_event_id": None,
    "observed_at": datetime.datetime(2024, 1, 2, 10, 0, 0, tzinfo=utc),
    "parser_profile": "quote-csv-profile/1",
    "universe_sha256": "a" * 64,
    "twse_sha256": "b" * 64,
    "tpex_sha256": "c" * 64,
}
rows = [{
    "stock_id": "2330",
    "date": day,
    "values": {"open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5,
               "volume": 1000, "tick_number": 10, "total_price": 10500.0,
               "last_buy": 10.4, "last_sell": 10.6},
}]

print(receipts.prepare_event(event, rows)["payload_sha256"])
result = receipts.submit_event(connect, event, rows)        # status == 'applied'
again = receipts.submit_event(connect, event, rows)         # status == 'already_applied', changed == 0
```

（以上數值皆為合成資料；`public.s_2330` 須先以 `ingestion.bootstrap` 建立。）

## 測試

`test_receipts.py` 使用 `unittest` 與假 connection/cursor，涵蓋：prepare_event 確定性、順序無關、signed zero、NaN、輸入不變、各欄型別與界限、完整欄位、invalid-before-connect、手寫 canonical digest；catalog 驗證各種不符；交易流程（首次提交、同 id 重試無 DML、A→B→重試 A、A→B→C、版本衝突、不同日期隔離、未初始化、價格／收據／head 各階段失敗回滾、rowcount 異常、commit 前失敗與 commit 成功後拋錯、close）及 head／收據損壞。需要 `psycopg2` 可匯入。Claude交付時未執行測試；Codex後續已完成上述驗收，原始交付與失敗紀錄保留。

## 儲存庫內的依賴路徑

本目錄不複製既有ingestion模組。使用前需將hash固定的`tools/db_ingestion`放入Python搜尋路徑；同時提供psycopg2，驗收使用已固定的DB client容器。從儲存庫根目錄執行單元可用：

```bash
PYTHONPATH=tools/db_ingestion python -m unittest discover -s tools/quote_receipts -p 'test_*.py' -v
```

本模組不自行驗證或切換依賴版本；外層整合入口須先核對ingestion SHA-256。測試環境與來源hash見驗收摘要。
