# verified_ingest_v2：同程序先驗證七檔擷取包、再提交行情

> **驗證狀態**：Claude Code實作、Codex獨立驗收。最終固定映像54項單元與隔離PG17的6,228列／56,052格、修訂／重播／回滾／驗證後換檔測試均通過。證據（本機紀錄）。

`verified_ingest_v2.py` 是已驗收 v1 `verified_ingest.py` 的小幅調整版，一個單次執行的 `apply` 入口：在**同一個程序**內呼叫固定雜湊的 `provenance_audit_v2.verify_bundle` 一次（七檔包的每個檔案只在這裡讀取並雜湊一次，wire 位元組由固定 codec 正規化一次並與保留文字逐位元組比對），驗證通過後，把它回傳的記憶體內 `prepared.event` 與 `prepared.rows` **直接**交給固定的 `receipts.submit_event`，最多嘗試一次連線與一次提交。驗證後不再開檔、重新解析、重跑 `prepare_inputs`、重新檢查，也不呼叫舊的 `offline_ingest.run_apply`（舊入口會重新讀檔）。沒有重試、沒有回放（replay）解析器、沒有另一條路徑。

## 範圍與限制（請先讀）

- **只接受七檔 v2 `http-capture` 包**：`manifest.json`、`provenance.json`、`universe.json`、`twse.http.bin`、`tpex.http.bin`、`twse.txt`、`tpex.txt`（provenance schema `quote-capture-provenance/2`）。**沒有** `archived-replay`、**沒有** v1 五檔包後備；`--require-mode` 只接受 `http-capture`，其他值在載入任何東西前即被拒絕。
- **只約束這一次呼叫**：本 CLI 保證「本次提交前已驗證 provenance 與 wire／文字綁定」，但**不是**全域強制。收據 schema、交易、初始化流程都沒有改；**輸出只含 `provenance_sha256` 與 `wire_text_binding_verified`（不含各市場 wire 雜湊）；wire 雜湊保存在 sidecar，sidecar 本身的摘要由呼叫者提供並在結果回報；兩者均不寫入資料庫**（沒有新增持久化表或 DB 層約束）。舊的 `offline_ingest.py apply` 與其他寫入者仍可不經驗證直接寫入。因此輸出**不含** `database_write_enforced:true`，審核器結果中的 `database_write_enforced` 必須為 `false` 才會通過檢查。
- **只是內部一致性檢查**：不證明資料來自交易所、不證明歷史公告時間、沒有簽章或可信時間戳。`request_sha256` 只檢查格式，`request_bytes_verified` 恆為 `false`；`claims` 三項（`historical_availability_verified`、`source_authenticity_verified`、`production_deployed`）恆為 `false`。呼叫者提供的兩個預期雜湊不是信任根。
- 不包含 HTTP、爬蟲、排程、訓練、交易、策略；沒有行情、報酬或部署宣稱。測試使用合成資料與**模擬**時間戳。
- 不重試：連線一次、提交一次，沒有延遲或自動重送；是否重送由操作者決定。
- 本模組沒有自寫 SQL；所有 SQL 與交易處理都在固定的 `receipts.py`／`ingestion.py`。初始化仍是分開、未改動的 `offline_ingest.py init`。
- 原有資料庫與既有還原副本**未被使用**；作者沒有連任何資料庫。

## 需求

- Python 3.11、Linux
- 同目錄：`provenance_audit_v2.py`（SHA-256 `26208bbe3a3990d20d895d9f00130f4b8283e45bcb8d68a72825f75dcfc4848a`）、`wire_encoding.py`、`quote_bundle.py`、`offline_ingest.py`、`dependencies/`（`archive.py`、`quotes.py`、`ingestion.py`、`receipts.py`）
- `psycopg2`（固定依賴 `ingestion.py` 需要；容器內以雜湊鎖定 wheel 離線安裝）
- 本模組本身只用標準函式庫；沒有新增依賴，沒有修改任何固定檔案或雜湊

## 用法

```
python verified_ingest_v2.py apply --manifest PATH --expected-manifest-sha256 HEX \
    --expected-provenance-sha256 HEX --require-mode http-capture
python verified_ingest_v2.py --help
```

- 嚴格手寫解析：四個選項都必填、各一次；不接受縮寫、`--opt=value`、未知或重複參數、`-h`、`apply --help`。錯誤訊息不回顯任何參數。
- 型別（須為精確 `str`）、小寫 64 位十六進位雜湊、`manifest.json` 檔名與唯一模式 `http-capture` 在**載入任何模組或讀任何環境變數之前**驗證。
- 不從環境變數取得參數，沒有預設值。`--help` 不讀輸入、不載入固定模組、不讀 DB 環境。

### 行程內 API

`apply_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256, required_mode, ctx=None)` 成功時回傳與 CLI 相同的結果字典；任何 `Exception` 都轉成 `IngestFailure`（只有 `stage`、`code`、`exit_code`、`unknown`、`sqlstate`、`provenance_checked_before_submit` 等固定標籤，不串接原始例外）。`ctx` 只能是 `None` 或全新的 `ApplyContext`（v2 新增 `codec=None` 欄位，與審核器 `_Ctx` 的 `command stage bundle entry codec` 相符；`codec` 已被設定者視為非全新而拒絕）。`KeyboardInterrupt` 原樣傳出；需要判斷中斷時結果是否可能未知，請傳入自己的 `ApplyContext` 並讀取 `ctx.db_started`。這是受信任的行程內 API，巢狀資料是可變的普通物件，**不是安全能力**。

## 環境變數

驗證**成功之後**才讀取，而且只讀這五個非空字串：`POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD`（固定 `offline_ingest.read_postgres_env`）。接著以固定的 `_scrub_libpq_environment` 從**本程序**的環境移除所有 `PG*` 變數（不影響父 shell 或其他程序）。不讀 `.env`、不使用 `DATABASE_URL`、沒有預設值或其他後備來源。驗證失敗時完全不讀這些變數。

## 讀取一次 → 同程序提交

1. 驗證參數（`apply_bundle` 同樣適用）。
2. 有界（256 KiB）、一般檔、不跟隨 symlink 地讀取 `provenance_audit_v2.py`，確認 SHA-256 後才編譯該位元組成全新模組；**不以名稱 import**，`sys.path`／`sys.modules` 中的同名模組一律忽略。
3. 以同一個 `ApplyContext` 呼叫 `verify_bundle` **恰好一次**：審核器載入固定的 `quote_bundle.py`、`wire_encoding.py`、入口與四個依賴，各檔只讀一次並雜湊，雜湊全數通過後才解碼；每個市場以原始 wire 與 header 呼叫一次 `normalize_body`，結果須與保留文字完全相同；之後 `prepare_inputs` 一次。
4. `_check_verified`（不讀檔）要求回傳值為審核器的 `VerifiedBundle`，且結果 `schema=quote-provenance-audit/2`、`command=audit`、`status=verified`、`mode=http-capture`、`observation_basis` 恰為 `local-receive-clock`、`claims` 恰為三個既有鍵且皆 `is False`、兩個雜湊與預期相符、`provenance_consistency_verified=true`、`wire_text_binding_verified=true`、`request_bytes_verified=false`、`database_write_enforced=false`，並保留與 v1 相同的身分／型別檢查（entry 與 ctx 相同、`Prepared`／`Dependencies` 型別、`prepared`／`parser_report` 為同一物件）。任何缺漏都在讀環境之前以 `internal/unexpected_result`（結束碼 4）失敗。
5. 之後才設 `verification_complete=true`，依序：`read_postgres_env()` → `_scrub_libpq_environment()` → `_ConnectionFactory(deps.ingestion, env, ctx)` → `_call_db(partial(deps.receipts.submit_event, factory, prepared.event, prepared.rows), deps, factory, "submit")`。commit／rollback／close 與錯誤分類都由固定的 `_run_transaction` 與 `_call_db` 負責；本模組不開自己的連線、不包裝交易、不修改 event／rows。
6. 收據 `status` 必須恰為 `applied` 或 `already_applied`。

### 與固定模組的刻意耦合（私有）

使用 `offline_ingest.py` 的私有輔助函式 `_scrub_libpq_environment`、`_ConnectionFactory`、`_call_db`，以及 `CliFailure`（`unknown`／`sqlstate`）、`Prepared`、`Dependencies`、`read_postgres_env`；使用審核器的 `verify_bundle`、`VerifiedBundle` 欄位（`result entry dependencies inputs prepared`）、`AuditFailure` 與 `_Ctx` 欄位名稱（含 `codec`）。因為這些檔案的位元組都被雜湊固定，耦合是可控的；任何固定檔變更都會讓啟動失敗，而不是悄悄改變行為，且變更時須重審。動態載入模組的例外類別各自不同，分類時一律取自本次載入的模組物件（不信任同名類別）。

## 執行期固定（pins）

| 檔案 | SHA-256 |
| --- | --- |
| `provenance_audit_v2.py`（由本程式固定） | `26208bbe3a3990d20d895d9f00130f4b8283e45bcb8d68a72825f75dcfc4848a` |
| `wire_encoding.py`（由審核器固定） | `0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5` |
| `quote_bundle.py`（由審核器固定） | `ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d` |
| `offline_ingest.py`（由 `quote_bundle.py` 固定） | `b6d6763c262c60b9641d8db7b7790cee3216de879a6f6fa4ec148d286f01f6f6` |
| 四個依賴（由入口固定） | `archive` `ac63e269…`、`quotes` `c95657ce…`、`ingestion` `150049c8…`、`receipts` `fe785398…` |

本程式沒有修改任何固定值。

## 收據身分 vs. wire／provenance

收據 schema 不變，也不持久化 sidecar 或 wire 雜湊；收據身分只取決於**保留的正規化文字**（其雜湊進入 event）與 event metadata（`event_id`、`source_date`、`revision`、`parent_event_id`、`observed_at`）。因此：

- 原始 wire 不同（如 UTF-8 與 MS950、不同 header 拼法、CP950 的 `a2cc`／`a451` 等價寫法），只要**正規化後文字位元組相同且 event metadata 相同**，就是**同一個資料庫事件**，即使 sidecar／wire 雜湊不同。是否重播為 `already_applied` 由真實資料庫行為決定，Codex 以真實 PG 驗證；單元測試的假資料庫只比對摘要，不構成交易證明。
- BOM 或換行不同會改變文字雜湊，因此即使解析出的數值列相同，收據 metadata／payload 也不同；同一 `event_id` 會是事件衝突，應使用新的 `event_id`／revision。
- 舊的 UTF-8 來源與新的 MS950 擷取來源，若解碼後文字位元組不同（含 BOM／換行差異），預設**不是**同一事件；相同時才是。
- 其他寫入者不受本入口約束。

## 成功輸出（`verified-quote-ingest-result/2`）

stdout 一行 JSON、stderr 為空。鍵：`schema, command, status, mode, observation_basis, manifest_sha256, provenance_sha256, request_sha256, request_bytes_verified, provenance_consistency_verified, wire_text_binding_verified, provenance_checked_before_submit, prepared, parser_report, receipt, claims`。其中 `command="apply"`、`status` 為 `applied`／`already_applied`、`mode="http-capture"`、`request_bytes_verified=false`、`provenance_consistency_verified=true`、`wire_text_binding_verified=true`、`provenance_checked_before_submit=true`，`claims` 三項皆 `false`。不輸出 wire 位元組，也**不**輸出 `database_write_enforced`。

## 錯誤輸出與結束碼

stderr 一行 JSON（`verified-quote-ingest-error/2`），鍵：`schema, status("error"), command("apply"|null), stage, code, database_outcome_may_be_unknown, provenance_checked_before_submit, sqlstate`。`stage`／`code` 皆經允許清單過濾（含新審核器代碼 `decode_failed`、`utf8_too_large`、`wire_text_mismatch`，皆為結束碼 2、已知未寫入）；`sqlstate` 為 `null` 或 5 個大寫英數字。不含路徑、參數、環境值、header、本文、例外文字、伺服器訊息或 traceback。若 codec 錯誤逃出審核器，會以固定標籤保守轉換（`decode_failed`／`utf8_too_large` → `decode`；header 階段 → `provenance/schema_invalid`；其餘 → `decode/unexpected_result`），不回顯內容，也不發明成功後備。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 輸入／參數／依賴／provenance／codec／環境／連線設定錯誤 |
| 3 | 資料庫（連線失敗、事件衝突、schema 不符、DB 失敗） |
| 4 | 非預期（含非預期收據、輸出序列化或 stdout 失敗） |
| 130 | 中斷 |

### 「資料庫結果可能未知」判定（沿用 v1）

| 情況 | stage／code | 結束碼 | unknown |
| --- | --- | --- | --- |
| 參數、依賴、驗證、codec 失敗 | 各自標籤 | 2（少數為 4） | false |
| 缺少／空的 POSTGRES 設定 | `environment`／`env_missing` | 2 | false |
| 連線設定無效（如埠號） | `connect`／`connection_config_invalid` | 2 | false |
| 連線失敗 | `connect`／`connection_failed` | 3 | false |
| 事件衝突 | `submit`／`event_conflict_event_id_reused`、`event_conflict_stale_or_missing_parent` | 3 | false |
| schema 不符 | `submit`／`schema_mismatch` | 3 | true（保守判定） |
| DB 失敗（含 commit 失敗） | `submit`／`database_failure`（附 `sqlstate`） | 3 | true |
| 收據 status 非預期 | `submit`／`unexpected_result` | 4 | true |
| 成功後結果序列化或 stdout 失敗 | `output`／`output_failed`（其他例外為 `unexpected`） | 4 | true（不宣稱已回滾） |
| 中斷 | 當時 stage／`interrupted` | 130 | 連線開始後 true，之前 false |
| 其他非預期例外 | 當時 stage／`unexpected` | 4 | 連線開始後 true，之前 false |

`provenance_checked_before_submit` 在驗證完成後的任何失敗中為 `true`，驗證前或驗證中失敗為 `false`。

## 測試與驗收

`test_verified_ingest_v2.py`（`unittest`）改寫自 v1 已驗收的 35 項，使用真實的固定審核器、wire codec、入口、解析器與小型手寫七檔範例（時間戳為**模擬**值）。只依賴正式固定檔，不匯入參考測試模組。驗證後只替換剛載入依賴中的 `ingestion.connect_from_env`（假連線，只計數 commit／rollback／close）與 `receipts.submit_event`（以真實 `prepare_event` 驗證記憶體資料，再以真實 `_run_transaction` 包住預設結果）；`_ConnectionFactory`、`_call_db` 與錯誤分類都是真的。涵蓋：

- UTF-8／MS950／混合成功與重播；v1／archived-replay／v1 形狀 provenance 一律拒絕；
- wire 雜湊、文字綁定、解碼失敗、UTF-8 過大、header 不被接受，全部在讀環境與連線前拒絕；
- 固定檔竄改／缺失（含新的審核器與 codec）、`sys.modules` 與 `sys.path` 汙染被忽略；
- `ApplyContext.codec` 新鮮度、`_check_verified` 缺少／為假的 wire 旗標與 `database_write_enforced` 在讀環境前拒絕；
- verify 一次、讀七檔各一次、normalize 兩次、prepare 一次，之後才是 env → scrub → factory → `_call_db` → submit → connect；
- submit 收到同一個 event／rows 物件且未被修改；驗證後改寫 wire＋文字、刪除 provenance 並禁止開檔，提交仍使用保留資料；
- 相同文字、不同 wire metadata 的重播（假資料庫僅描述，真實行為由 Codex 驗證）、BOM／換行差異改變 receipt metadata；
- 只傳五個 POSTGRES 值、PG* 只從本程序移除、`.env` 不讀；連線設定、連線失敗、事件衝突、schema、DB 失敗與 SQLSTATE 過濾、commit 未知、連線前後中斷、非預期收據、序列化與 stdout 失敗，並以計數證明只嘗試一次；
- 不輸出秘密、不寫檔、不連網、不變更固定檔。

這些是**模擬**的資料庫行為，不驗證真實交易語意；真實 PostgreSQL 的交易、重播、修訂、回滾與檢查後來源變動由 Codex 在全新的臨時資料庫另外驗證。測試不使用子行程、網路或資料庫。初版及審查修正後的54項測試均通過；另已完成獨立PG17真實交易驗收，範圍與結果詳見證據。

## 容器

`Dockerfile` 沿用既有 v1 映像定義：官方基底（`python:3.11.16-slim-trixie@sha256:e41613d4…`）、雜湊鎖定的離線 wheel 安裝（`requirements.lock`、`wheels/` 需另行在建置情境備妥；`--network=none`、`--require-hashes`、`--only-binary=:all:`）、UID/GID 1000。明確複製九個 Python 檔：`verified_ingest_v2.py`、`provenance_audit_v2.py`、`wire_encoding.py`、`quote_bundle.py`、`offline_ingest.py` 與四個依賴（加上 `Dockerfile`、`requirements.lock` 與 wheel，建置情境共 12 個檔案）；不複製資料、測試、`.env`，也不使用 `COPY .`。`ENTRYPOINT ["python", "/app/verified_ingest_v2.py"]`、`CMD ["--help"]`。執行時建議唯讀掛載輸入、以未追蹤且權限 0600 的 `--env-file` 傳入五個 POSTGRES 值，且只開放到目標資料庫的網路。固定映像已建置並驗收，詳見[容器](../../containers/verified-ingestion-v2/README.md)。

## 版本

- 本入口：`verified_ingest_v2.py`，結果／錯誤 schema `verified-quote-ingest-result/2`／`verified-quote-ingest-error/2`。
- 審核器：`provenance_audit_v2.py`（結果 `quote-provenance-audit/2`，provenance `quote-capture-provenance/2`，codec profile `quote-wire-codec/1`）。
- 基於已驗收的 v1 `verified_ingest.py`（`verified-quote-ingest-result/1`），v1 保持封存、不被匯入或修補。
