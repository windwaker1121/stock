# stock-db-ingestion：PostgreSQL 結構初始化與原子化部分 upsert

本目錄提供單一模組 `ingestion.py`（加上單元測試 `test_ingestion.py`），用於離線匯入股票資料：

- `connect_from_env`：從**明確傳入的** mapping 建立連線，有上限的重試。
- `bootstrap`：在單一交易內確保 `public.date`、`public.pe_date`、`public.stock_name` 與 `public.s_<id>` 存在且結構相符。
- `write_batch`：在單一交易內，把一批資料以「只更新有提供的欄位」的方式 upsert 到既有的 `public.s_<id>`。

本機已完成修訂版驗收：38項單元測試；PostgreSQL 14.24／17.12 各13組交易／並行案例、15組結構相容案例及1,001筆位元／重播檢查。工具尚未接入原爬蟲或部署。詳細執行條件與限制見驗收證據（本機紀錄）。

## 需求

- Python 3.11 以上
- psycopg2 2.9.x（唯一的第三方相依）
- 目標 PostgreSQL 14 / 17（catalog 查詢以這兩版為準）

匯入模組時不做任何 I/O：不讀環境變數、不讀 `.env`、不建立連線或全域 cursor。沒有 CLI。

## API 與範例

### `connect_from_env(env, *, attempts=3, delay=0.1, connect_fn=None, sleep_fn=time.sleep)`

`env` 必須是 mapping，且包含下列鍵（值皆為字串）：

| 鍵 | 規則 |
|---|---|
| `POSTGRES_HOST` | 非空字串 |
| `POSTGRES_PORT` | 1..65535 的整數字串（僅 ASCII 數字、不可有正負號、空白或前導 0） |
| `POSTGRES_DB` | 非空字串 |
| `POSTGRES_USER` | 非空字串 |
| `POSTGRES_PASSWORD` | 非空字串 |

任何值含 NUL 字元都會被拒絕。`attempts` 必須是 1..5 的 `int`；`delay` 必須是 0..2 的有限 `int`/`float`（非 `bool`），超大整數（例如 `10**1000`）也會在連線前以 `InputError` 拒絕。連線固定使用 `connect_timeout=3`、`application_name='stock-offline-ingestion'`、`options='-c statement_timeout=10000 -c lock_timeout=5000'`。回傳的連線由呼叫端負責關閉。

```python
import ingestion

env = {
    "POSTGRES_HOST": "db.example.invalid",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "stocks",
    "POSTGRES_USER": "ingest",
    "POSTGRES_PASSWORD": "<由呼叫端從安全來源取得，切勿寫進檔案>",
}

conn = ingestion.connect_from_env(env, attempts=3, delay=0.5)
try:
    ...
finally:
    conn.close()
```

若呼叫端想使用行程環境變數，必須自行明確傳入，例如 `ingestion.connect_from_env(os.environ)`；模組本身不會自動讀取。

### `bootstrap(connect, stock_ids)`

`connect` 是「每次呼叫都回傳一條新連線」的 callable；`bootstrap` 只呼叫它一次，並負責關閉該連線。

```python
def connect():
    return ingestion.connect_from_env(env)

result = ingestion.bootstrap(connect, ["2330", "0050", "006208"])
# 第一次（空資料庫）：
# {'tables_created': ['date', 'pe_date', 'stock_name', 's_0050', 's_006208', 's_2330'],
#  'tables_checked': ['date', 'pe_date', 'stock_name', 's_0050', 's_006208', 's_2330']}
# 第二次：tables_created == []，且不執行任何 DDL
```

- 順序固定：先三個基礎表，再依股票代號排序後的 `s_<id>`。`tables_checked` 包含所有請求的表（含基礎表），`tables_created` 是其中本次新建的子集合。
- 整個流程是單一交易：先 `SET LOCAL search_path TO pg_catalog, pg_temp`，再取得本工具固定的 `pg_advisory_xact_lock`，之後才檢查/建立表；任何錯誤（包括 DDL 之後）都會 rollback。
- 只使用 `public` schema 與完整限定名稱；不會 `ALTER` 或 `DROP` 任何東西，也不碰無關的表。
- 新建的表也會立即以同一套規則驗證。
- 新建的 `s_<id>` 一律只有 `date` 加上 13 個 `FIELD_NAMES` 欄位。

#### 既有股票表的 `eps` / `bps` 相容

依審查提供的唯讀盤點，原始資料庫中的股票表有三種形態：多數在 13 個欄位之後還有 `eps, bps`，少數只有原始 13 欄，極少數只多了 `eps`。因此既有的 `s_<id>` 只接受以下三種欄位組合（順序固定）：

| 形態 | 欄位 |
|---|---|
| 基本 | `date` + 13 個 `FIELD_NAMES` |
| 加 eps | 基本 + `eps` |
| 加 eps、bps | 基本 + `eps`, `bps` |

`eps`/`bps` 必須是 `DOUBLE PRECISION`（float8）、可為 NULL、沒有預設值、非 identity/generated，且不可有 unique/PK 等約束。只有 `bps` 沒有 `eps`、順序顛倒、或任何其他額外欄位都會以 `SchemaMismatch(..., "columns")` 拒絕。基礎表（`date`、`pe_date`、`stock_name`）不接受額外欄位。

`bootstrap` 不會為既有表新增或刪除 `eps`/`bps`（絕不 `ALTER`），`write_batch` 也不會寫入它們：`eps`/`bps` 不在 `FIELD_NAMES` 中，放在 `values` 裡會被當成未知欄位拒絕；upsert 只更新有提供的欄位，所以既有列的 `eps`/`bps` 資料保持不變，新插入的列在這兩欄為 NULL。

### `write_batch(connect, rows)`

```python
import datetime, math

rows = [
    {"stock_id": "0050", "date": datetime.date(2024, 1, 2),
     "values": {"open": 140.5, "close": 141, "volume": None}},
    {"stock_id": "2330", "date": datetime.date(2024, 1, 2),
     "values": {"pe": math.nan}},
]
ingestion.write_batch(connect, rows)
# {'submitted': 2, 'changed': <實際插入或更新的列數>}
```

- 每一列必須是恰好含 `stock_id`、`date`、`values` 三個鍵的 dict。
- `date` 必須是 `datetime.date`（`datetime.datetime` 會被拒絕）。
- `values` 是非空 dict，鍵必須屬於 `FIELD_NAMES`：
  `open, high, low, close, volume, tick_number, total_price, last_buy, last_sell, rev, pe, pn, dy`。
- 值只能是內建 `int`、`float`（不接受 `bool`）或 `None`。數字一律轉成 float64；`+Inf`、`-Inf` 與轉換溢位（例如 `10**400`）會被拒絕；NaN 保留。
- 同一批內重複的 `(stock_id, date)` 會被拒絕，即使欄位不重疊。
- 上限 100000 列。整批在連線前完成驗證；空批次直接回傳 `{'submitted': 0, 'changed': 0}`，不會連線。
- `write_batch` 不會建立表；目標表不存在時回報 `DatabaseFailure`（SQLSTATE `42P01`），請先執行 `bootstrap`。
- 不會更新 `date.done`、`pe_date.done` 或 `stock_name`。

## 缺省、`None` 與 NaN 的差別

| `values` 中的情況 | 結果 |
|---|---|
| 欄位**沒有出現**（缺省） | 既有列的該欄位保持不變；新列則為 NULL |
| 欄位值為 `None` | 明確寫入 NULL（清除既有值） |
| 欄位值為 `float('nan')` | 寫入 IEEE NaN（不是 NULL） |

衝突時只更新有提供的欄位（`ON CONFLICT (date) DO UPDATE SET <提供的欄位> = EXCLUDED.<欄位>`），並以 `IS DISTINCT FROM` 防護：若所有提供的欄位都與既有值相同，就不做實體更新，`changed` 不會增加。比較的對象是 `pg_catalog.float8send(...)`，也就是 float64 的位元表示，因此：

- 重複寫入相同的數值、NULL 或 NaN 都是 no-op；
- `-0.0` 與 `0.0` 視為不同值（會更新），以保留位元層級的精確度。這是刻意的語意選擇：no-op 判斷是「位元相同」，不是 SQL 的 float8 相等（後者會把 `-0.0 = 0.0` 視為相等）。

所有數值欄位的 `VALUES` 參數（包括 `None` 與 NaN）都明確寫成 `%s::pg_catalog.float8`，日期參數則不轉型。原因：psycopg2 會把 `-0.0` 渲染成 ` -0.0`，若沒有明確轉型，它會被當成 numeric 常值，在多列 `VALUES` 型別推斷與 INSERT 目標欄位轉型時失去負號（審查在 PG14 上實際觀察到 `-0.0` 被存成 `+0.0`）。加上轉型後解析為 `-(0.0::float8)`，即 float8 的 `-0.0`；因此該 placeholder 刻意不加括號。單元測試檢查 SQL 文字；另由兩個真實隔離資料庫驗證儲存位元。

NaN 的保證是值與缺值語意；不保證保留 Python NaN 的 payload／符號位元，驅動會序列化為 PostgreSQL NaN。有限值與正負零才是本輪逐位元往返驗收的對象。本次負零差異沒有被認定為實際模型選股變化。

`changed` 是各陳述式 rowcount 的總和：插入或更新為 1，no-op 為 0。

## 有上限的重試

- 只有在**建立連線**時發生的 `psycopg2.OperationalError` 會重試；呼叫次數最多為 `attempts`（1..5），中間最多 `attempts - 1` 次 `sleep_fn(delay)`（`delay` 為 0..2 的有限數）。
- 其他例外不重試，直接轉為 `ConnectionFailure`。
- 交易、陳述式與 commit **一律不重試**。commit 失敗時結果可能不明（例如連線在 commit 期間中斷），模組只 rollback、關閉連線並回報，由呼叫端判斷是否要以相同資料重送；冪等性只描述同一輸入在相同資料狀態下重播的效果；若期間已有其他寫入者提交更新，重送舊批次仍可能覆寫較新值，須先釐清提交結果與版本順序。

## 整批單一交易

`write_batch` 使用一條新連線、一個交易、只 commit 一次。COMMIT 前失敗會嘗試整批 rollback；已驗收的陳述式與延遲約束失敗沒有留下部分寫入。若提交期間斷線，仍依前述規則視為結果不明。列會先依 `(stock_id, date)` 排序，讓並行的寫入者以一致的順序取得列鎖、降低死結機率。連續且同股票、同欄位集合的列會合併成多列 `INSERT`（每句最多 500 列），識別字一律用 `psycopg2.sql.Identifier`，值一律用參數傳入。

## 例外

| 例外 | 時機 |
|---|---|
| `InputError`（也是 `ValueError`） | 輸入驗證失敗；一定發生在連線之前 |
| `ConnectionFailure` | 無法建立連線 |
| `SchemaMismatch` | 既有表結構不符；有 `.table` 與 `.category` 屬性 |
| `DatabaseFailure` | SQL 或 commit 失敗；有 `.sqlstate` 屬性（可能為 `None`）。拋出前會嘗試 rollback 並關閉連線。若失敗發生在 COMMIT 之前，則確定沒有提交；若是 COMMIT 本身失敗，伺服器端結果**未知**（可能已提交，也可能沒有），不會自動重試 |

訊息不會包含使用者輸入值、環境變數值或資料庫原始訊息；`ConnectionFailure` 與 `DatabaseFailure` 不會串接原始例外（`__cause__` 與 `__context__` 都是 `None`）。`SchemaMismatch` 只會寫出表名與高階類別（例如 `columns`、`column defaults`、`constraints`、`indexes`、`serial sequence`、`triggers`），不會寫出資料庫細節。

## 結構驗證規則（摘要）

全部透過 `pg_catalog` 參數化查詢，不使用未限定的 `information_schema` 名稱，也不 eval 任何 SQL：

- 必須是一般的永久表（relkind `r`、非 typed table、非 unlogged），不可有繼承/分割、RLS、使用者 trigger 或 rewrite rule；同名但種類不對（例如 view）一律拒絕。
- 欄位名稱、順序、型別、typmod、NOT NULL、collation 必須完全相同；不可為 identity 或 generated 欄位。唯一例外是既有 `s_<id>` 結尾可選的 `eps` 或 `eps, bps`（見上文）。
- 預設值：`date`/`pe_date` 的 `serial` 必須是 int4，且預設值為 `nextval(...)`，指向由 `pg_get_serial_sequence` 取得、透過 `pg_depend` 確認擁有關係的 int4 sequence；`done` 必須預設為 `false`（接受 `false` 或 `'false'::boolean` 等等價寫法）；其他欄位不可有預設值。
- 約束：主鍵必須恰好在指定欄位上；`date`/`pe_date` 必須有 `date` 的 UNIQUE；主鍵欄位上多餘的 UNIQUE 可接受但不要求；不可有其他 unique/check/FK/exclusion 約束；所有約束必須不可延遲。
- 索引：不可有非約束的 unique index；約束的索引必須有效且即時、不可為 `NULLS NOT DISTINCT`；一般非 unique 索引允許。
- 不符時拋出 `SchemaMismatch`，**絕不**自動修復。

## 支援的股票代號範圍

股票代號必須是 `str`，且完全符合 ASCII `[0-9]{3,12}`（3 到 12 位 ASCII 數字），前導 0 會保留（`"0050"` 對應 `public.s_0050`）。不接受英文字母代號（例如部分 ETF/權證的字母後綴）、全形或其他 Unicode 數字、空白或換行。`bootstrap` 一次最多 10000 個代號，且不可重複。

## 大型股票池初始化

2,623 檔的隔離空庫測試中，一次交易建表觸發 SQLSTATE `53200`；伺服器明確回報鎖表共享記憶體不足，失敗後 public 仍無任何表。該測試設定為 max_connections=20、max_locks_per_transaction=64、max_prepared_transactions=0。

預先切成每批100檔後，27筆交易完成2,626張表（含3個基礎表），再跑同樣批次全部零DDL。這是已驗收的測試設定，不是所有部署的通用容量保證。每次 bootstrap 呼叫各自原子化，整個27批流程不屬於單一交易；中斷後可對已完成批次重入核對。函式不會自動切批或重試失敗交易。

```python
ids = sorted(stock_ids)  # 呼叫端先確認整個清單合法、無重複
for offset in range(0, len(ids), 100):
    ingestion.bootstrap(connect, ids[offset:offset + 100])
```

`max_locks_per_transaction` 控制共享鎖表的配置，並非每筆交易一律只能鎖64個物件；涉及大量資料表時須考慮整體資源。[PostgreSQL 17 鎖管理文件](https://www.postgresql.org/docs/17/runtime-config-locks.html)

## 原始來源中不變的部分

- 不修改既有爬蟲或服務的程式碼，也不遷移既有服務；本模組只是一個獨立函式庫。
- 表結構沿用原始 CSV 與爬蟲 `create_stock` 的定義，只會建立缺少的表，不會 `ALTER`/`DROP`。
- 既有股票表上的 `eps`/`bps` 欄位與資料原樣保留；本模組不建立、不寫入、不移除它們。
- 不寫入 `date.done`、`pe_date.done`、`stock_name`。
- **沒有任何「來源完成」標記**：`write_batch` 成功只代表該批資料已提交，不代表某日期或某來源已完整匯入；若需要完成標記，必須由呼叫端另行設計。

## 已知限制

- 目前只驗證上述固定 PostgreSQL 14.24／17.12 與 psycopg2-binary 2.9.13、Python 3.11.16；未驗證其他主版本、跨主機或全量原始資料遷移。
- libpq 仍可能讀取本模組沒有明確指定的其他 `PG*` 環境變數（例如 `PGSSLMODE`、`PGSERVICE` 等）。主機、埠、資料庫、使用者、密碼與 options 都是明確傳入，所以不會被這些環境變數覆蓋。
- **未宣稱已驗證完整的原始資料庫**：`eps`/`bps` 相容規則只依據欄位清單的盤點；原始資料庫中這些表（以及基礎表）的實際 nullability、預設值、約束與索引尚未被檢視，若與上述規則不同，`bootstrap` 會以 `SchemaMismatch` 拒絕而不是修復。
- 驗證不涵蓋所有可能的 catalog 差異（例如欄位的 statistics/storage 設定、權限、event trigger、表的擁有者）。
- `write_batch` 不驗證表結構；建議先執行 `bootstrap`。它也不與 `bootstrap` 共用 advisory lock。
- 超過 2^53 的整數不一定能由 float64 精確表示，轉換可能失去精度。
- 單批 100000 列在一個交易內，鎖會持有到 commit；`statement_timeout`（10 秒）適用於每一句。
- 單元測試以 mock 模擬 catalog 回應，只能驗證程式邏輯，不能證明 SQL 在真實伺服器上的語意。

## 單元測試

```
python -m unittest test_ingestion
```

已在固定 client 容器執行，38項通過。測試涵蓋：無效輸入不會呼叫 `connect`（含 `delay=10**1000`）、空批次、前導 0、數值轉換與 NaN/NULL、重試的精確呼叫與 sleep 次數、哨兵密碼不出現在 `str()` 與 traceback、交易/commit 失敗時 rollback 與關閉、匯入時不連線、bootstrap 的結構接受/拒絕情境（含 `eps`/`bps` 三種接受形態與各種漂移）、upsert SQL 的組成（含數值 placeholder 的 `::pg_catalog.float8` 轉型與不觸碰 `eps`/`bps`）。
