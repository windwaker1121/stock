# verified_ingest：同程序先驗證來源紀錄、再提交行情

`verified_ingest.py` 是一個小型、單次執行的 `apply` 入口：在**同一個程序**內呼叫固定雜湊的 `provenance_audit.verify_bundle` 一次（五檔包與 sidecar 的每個檔案只在這裡讀取並雜湊一次），驗證通過後，把它回傳的記憶體內 `prepared.event` 與 `prepared.rows` **直接**交給固定的 `receipts.submit_event`，最多嘗試一次連線與一次提交。驗證後不再開檔、重新解析、重跑 `prepare_inputs`、重新檢查或呼叫舊的 `offline_ingest.run_apply`（舊入口會重新讀檔）。

> **驗證狀態**：Claude Code 實作，Codex 已獨立完成固定映像35項單元與全新隔離PG17真實資料驗收。詳細結果與限制見驗收證據（本機紀錄）。

## 範圍與限制（請先讀）

- **只約束這一次呼叫**：本 CLI 保證「本次提交前已驗證 provenance」，但**不是**全域強制。收據 schema、交易、初始化流程都沒有改；**sidecar 雜湊只出現在輸出中，不寫入資料庫**（沒有新增 sidecar 持久化表或 DB 層約束）。舊的 `offline_ingest.py apply` 與其他寫入者仍可不經驗證直接寫入。因此輸出**不含** `database_write_enforced:true` 之類的全域宣稱。
- **只是內部一致性檢查**：不證明資料來自交易所、不證明歷史公告時間、沒有簽章或可信時間戳。`request_sha256` 只檢查格式，`request_bytes_verified` 恆為 `false`；`claims` 三項（`historical_availability_verified`、`source_authenticity_verified`、`production_deployed`）恆為 `false`。
- 不包含 HTTP、爬蟲、排程、訓練、交易、策略或任何報酬宣稱；單元使用合成資料，Codex另用既存真實行情封存驗收；沒有新行情擷取或獲利宣稱。
- 不重試：連線一次、提交一次，沒有延遲或自動重送；是否重送由操作者決定。
- 本模組沒有自寫 SQL；所有 SQL 與交易處理都在固定的 `receipts.py`／`ingestion.py`。
- 原有 `stock-postgres`／`stock_pgdata` 與既有還原副本**未被使用**；作者沒有連任何資料庫。

## 需求

- Python 3.11、Linux
- 同目錄：`provenance_audit.py`（SHA-256 `3344c87539cf0fc6714786219154fabbd3db3c56d48ddc7193f6d2ba481769f7`）、`quote_bundle.py`、`offline_ingest.py`、`dependencies/`（`archive.py`、`quotes.py`、`ingestion.py`、`receipts.py`）
- `psycopg2`（固定依賴 `ingestion.py` 需要；容器內以雜湊鎖定 wheel 離線安裝）
- 本模組本身只用標準函式庫；沒有新增依賴，沒有修改任何固定檔案或雜湊

## 用法

```
python verified_ingest.py apply --manifest PATH --expected-manifest-sha256 HEX \
    --expected-provenance-sha256 HEX --require-mode archived-replay|http-capture
python verified_ingest.py --help
```

- 嚴格手寫解析：四個選項都必填、各一次；不接受縮寫、`--opt=value`、未知或重複參數、`-h`、`apply --help`。錯誤訊息不回顯任何參數。
- 型別、小寫 64 位十六進位雜湊、模式與 `manifest.json` 檔名在**載入任何模組或讀任何環境變數之前**驗證。
- `--require-mode` 必須明確指定，不自動偵測；與 sidecar 的 `mode` 不同即拒絕。
- 不從環境變數取得參數，沒有隱含預設值。
- `--help` 不讀輸入、不載入固定模組、不讀 DB 環境。

### 行程內 API

`apply_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256, required_mode, ctx=None)` 成功時回傳與 CLI 相同的結果字典；任何 `Exception` 都轉成 `IngestFailure`（只有 `stage`、`code`、`exit_code`、`unknown`、`sqlstate`、`provenance_checked_before_submit` 等固定標籤，不串接原始例外）。`ctx` 只能是 `None` 或全新的 `ApplyContext`。`KeyboardInterrupt` 原樣傳出；需要判斷中斷時結果是否可能未知，請傳入自己的 `ApplyContext` 並讀取 `ctx.db_started`。

## 環境變數

驗證**成功之後**才讀取，而且只讀這五個非空字串：`POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD`（固定 `offline_ingest.read_postgres_env`）。接著以固定的 `_scrub_libpq_environment` 從**本程序**的環境移除所有 `PG*` 變數，讓 libpq 無法拿它們當預設值（不影響父 shell 或其他程序）。不讀 `.env`、不使用 `DATABASE_URL`、沒有其他後備來源。驗證失敗時完全不讀這些變數。

## 時間與上限

| 項目 | 值（來自固定模組） |
| --- | --- |
| 連線逾時 | `connect_timeout=3` 秒，嘗試 1 次、延遲 0 |
| 語句／鎖逾時 | `statement_timeout=10000` ms、`lock_timeout=5000` ms |
| `provenance_audit.py` 啟動讀取 | 256 KiB、一般檔、不跟隨 symlink |
| manifest／provenance | 各 64 KiB |
| universe | 256 KiB，最多 10,000 檔 |
| UTF-8 市場檔／archive | 8 MiB／16 MiB |
| 單一事件列數 | 最多 10,000 |

整體執行時間沒有額外的總逾時；中斷（Ctrl-C）會依下表回報。

## 處理順序

1. 驗證參數（`apply_bundle` 同樣適用）。
2. 有界讀取 `provenance_audit.py`，確認 SHA-256 後才編譯該位元組成全新模組；**不以名稱 import**，`sys.path`／`sys.modules` 中的同名模組一律忽略。審核器再依序驗證 `quote_bundle.py`（`ae562…`）、`offline_ingest.py`（`b6d6…`）與四個依賴。
3. 以同一個 `ApplyContext`（相容審核器 `_Ctx` 的 `command/stage/bundle/entry`，以及入口的 `db_started/batches_completed`；另以 `auditor` 欄位保存審核器）呼叫 `verify_bundle` **恰好一次**；此時 `verification_complete=False`、`db_started=False`。
4. 檢查回傳的 `VerifiedBundle` 形狀（型別、雜湊、模式、與 `prepared` 的同一性；不讀檔），然後設 `verification_complete=True`。
5. `read_postgres_env()` → `_scrub_libpq_environment()` → `_ConnectionFactory(deps.ingestion, env, ctx)` → `_call_db(partial(deps.receipts.submit_event, factory, prepared.event, prepared.rows), deps, factory, "submit")`。commit／rollback／close 與錯誤分類都由固定的 `_run_transaction` 與 `_call_db` 負責；本模組不開自己的連線、不包裝交易、不修改 event／rows。
6. 收據 `status` 必須恰為 `applied` 或 `already_applied`。

### 與固定模組的刻意耦合

使用 `offline_ingest.py` 的私有輔助函式 `_scrub_libpq_environment`、`_ConnectionFactory`、`_call_db`，以及 `CliFailure`（`unknown`／`sqlstate`）、`Prepared`、`Dependencies`、`read_postgres_env`；使用審核器的 `verify_bundle`、`VerifiedBundle` 欄位（`result entry dependencies inputs prepared`）、`AuditFailure` 與 `_Ctx` 欄位名稱。因為這些檔案的位元組都被雜湊固定，耦合是可控的；任何固定檔變更都會讓啟動失敗，而不是悄悄改變行為。動態載入模組的例外類別各自不同，分類時一律取自本次載入的模組物件。`receipts.submit_event` 內部會在記憶體中再驗證一次 event／rows（不讀檔）。

## 成功輸出（`verified-quote-ingest-result/1`）

stdout 一行 JSON、stderr 為空。鍵：`schema, command, status, mode, observation_basis, manifest_sha256, provenance_sha256, request_sha256, request_bytes_verified, provenance_consistency_verified, provenance_checked_before_submit, prepared, parser_report, receipt, claims`。其中 `command="apply"`、`status` 為 `applied`／`already_applied`、`request_bytes_verified=false`、`provenance_consistency_verified=true`、`provenance_checked_before_submit=true`，`claims` 三項皆 `false`。`prepared`／`parser_report` 與審核器結果相同。

## 錯誤輸出與結束碼

stderr 一行 JSON（`verified-quote-ingest-error/1`），鍵：`schema, status("error"), command("apply"|null), stage, code, database_outcome_may_be_unknown, provenance_checked_before_submit, sqlstate`。`stage`／`code` 皆經允許清單過濾；`sqlstate` 為 `null` 或 5 個大寫英數字。不含路徑、參數、環境值、例外文字、伺服器訊息或 traceback。stdout 為空（唯一例外：成功後寫 stdout 途中失敗，可能留下部分輸出）。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 輸入／參數／依賴／provenance／環境／連線設定錯誤 |
| 3 | 資料庫（連線失敗、事件衝突、schema 不符、DB 失敗） |
| 4 | 非預期（含非預期收據、輸出序列化或 stdout 失敗） |
| 130 | 中斷 |

### 「資料庫結果可能未知」判定

| 情況 | stage／code | 結束碼 | unknown |
| --- | --- | --- | --- |
| 參數、依賴、驗證失敗 | 各自標籤 | 2 | false |
| 缺少／空的 POSTGRES 設定 | `environment`／`env_missing` | 2 | false |
| 連線設定無效（如埠號） | `connect`／`connection_config_invalid` | 2 | false |
| 連線失敗 | `connect`／`connection_failed` | 3 | false |
| 事件衝突 | `submit`／`event_conflict_event_id_reused`、`event_conflict_stale_or_missing_parent` | 3 | false |
| schema 不符 | `submit`／`schema_mismatch` | 3 | true（沿用固定入口的保守判定） |
| DB 失敗（含 commit 失敗） | `submit`／`database_failure`（附 `sqlstate`） | 3 | true |
| 收據 status 非預期 | `submit`／`unexpected_result` | 4 | true |
| 成功後結果序列化或 stdout 失敗 | `output`／`output_failed`（其他例外為 `unexpected`） | 4 | true（不宣稱已回滾） |
| 中斷 | 當時 stage／`interrupted` | 130 | 連線開始後 true，之前 false |
| 其他非預期例外 | 當時 stage／`unexpected` | 4 | 連線開始後 true，之前 false |

`provenance_checked_before_submit` 在驗證完成後的任何失敗中為 `true`，驗證前或驗證中失敗為 `false`。

## 測試

`test_verified_ingest.py`（`unittest`）使用真實的固定審核器、入口、解析器與小型手寫 CSV／archive／provenance 範例（http-capture 時間戳全為**模擬**值）。驗證後只替換剛載入的依賴模組中的兩個轉接點：`ingestion.connect_from_env`（回傳只計數 commit／rollback／close 的假連線）與 `receipts.submit_event`（以真實 `prepare_event` 驗證記憶體資料，再以真實 `_run_transaction` 包住預設結果）。`_ConnectionFactory`、`_call_db` 與錯誤分類都是真的。涵蓋：

- 參數／help 錯誤不載入任何東西；無效 body／provenance／模式／雜湊／固定檔竄改都不讀 DB 環境、不連線；
- 驗證、讀檔、prepare 各一次，之後才是 env → scrub → factory → `_call_db` → submit → connect；
- submit 收到同一個 event／rows 物件且未被修改；驗證後經測試掛鉤改寫／刪除輸入檔並禁止開檔，提交仍使用原值與原摘要；
- 兩種模式的 applied／already_applied 結果保留 prepared／report／摘要與 false claims；
- 只傳五個 POSTGRES 值、PG* 只從本程序移除、`.env` 不讀、無後備與重試；
- 連線設定、連線失敗、事件衝突、schema、DB 失敗與 SQLSTATE 過濾、commit 未知、連線前／後中斷、非預期收據、序列化與 stdout 失敗，並以計數證明只嘗試一次；
- 不輸出秘密、不寫檔、不連網、不變更固定檔。

這些是**模擬**的資料庫行為，不驗證真實交易語意；真實 PostgreSQL 的交易、重播、修訂、回滾與檢查後來源變動由 Codex 在全新的臨時資料庫另外驗證。測試不使用子行程、網路或資料庫。

**Codex驗收結果**：35項單元、0跳過、無資源警告；兩個全新PG17資料庫分別驗證重播／擷取模式，均重現6,228筆、56,052數值格。重播不改寫、修訂／舊版本重送、整批回滾與驗證後來源變動皆通過。擷取模式資料來自前階段本機TLS模擬，不是新交易所擷取。

## 容器

`Dockerfile` 使用與 provenance-audit 相同的官方基底映像（`python:3.11.16-slim-trixie@sha256:e41613d4…`）與雜湊鎖定的離線 wheel（`requirements.lock`、`wheels/` 需另行在建置情境備妥），明確複製 `verified_ingest.py`、`provenance_audit.py`、`quote_bundle.py`、`offline_ingest.py` 與四個依賴；不複製資料、測試、`.env`，也不使用 `COPY .` 或 shell 入口腳本。以 UID/GID 1000 執行，`ENTRYPOINT ["python", "/app/verified_ingest.py"]`、`CMD ["--help"]`。執行時建議唯讀掛載輸入、以未追蹤、權限0600的 `--env-file` 傳入五個 POSTGRES 值，且只開放到目標資料庫的網路。映像已本機建置及驗收，未發布。

## 整合紀錄

初版單元中一項兩模式的順序斷言寫反，僅修正預期tuple；正式程式不變。單行差異（本機紀錄）。使用[容器建置與執行說明](../../containers/verified-ingestion/README.md)。
