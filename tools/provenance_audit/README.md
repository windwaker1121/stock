# provenance_audit：五檔包與來源紀錄的只讀一致性檢查

`provenance_audit.py` 對既有的五檔輸入包（`universe.json`、`twse.(txt|archive)`、`tpex.(txt|archive)`、`provenance.json`、`manifest.json`）做**嚴格只讀**的內部一致性檢查。它重用固定雜湊的 `quote_bundle.py`、`offline_ingest.py` 與四個固定依賴，不複製解析器或發布演算法，也不呼叫 build 或任何 HTTP 功能。

> **重要限制**：本工具是**內部一致性檢查，不是真實性或簽章證明**。它不證明資料來自交易所、不證明歷史公告時間，也不提供可信時間戳。預期雜湊由呼叫者提供並負責。檢查通過後，檔案仍可能被替換；本工具**無法防止之後另行執行的 apply 讀到不同的檔案**。日後若整合 apply，必須在同一次讀取中使用同一份已驗證位元組再提交。舊匯入器目前不強制執行 provenance。

> **驗證狀態**：本檔案與程式由 Claude Code 撰寫，作者**未執行任何命令或測試**。測試由 Codex 獨立執行；在 Codex 回報前，不應視為已通過驗收。

## 需求

- Python 3.11、Linux
- 同目錄的 `quote_bundle.py`、`offline_ingest.py` 與 `dependencies/`（`archive.py`、`quotes.py`、`ingestion.py`、`receipts.py`）
- 只用標準函式庫與上述固定模組；不新增依賴

## 用法

```
python provenance_audit.py audit --manifest PATH --expected-manifest-sha256 HEX \
    --expected-provenance-sha256 HEX --require-mode archived-replay|http-capture
python provenance_audit.py --help
```

- 四個選項都必填且各只能出現一次；不接受縮寫、`--opt=value`、未知或重複參數。
- `--manifest` 的檔名必須是 `manifest.json`；`provenance.json` 固定為同目錄的兄弟檔。
- 雜湊必須是小寫 64 位十六進位。
- `--require-mode` 由操作者明確指定，**不自動偵測**；與 sidecar 的 `mode` 不同即拒絕。
- 不讀環境變數或 `.env`，不連網、不連資料庫、不寫任何檔案。
- `--help` 不載入固定模組、不做檔案讀取。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 輸入／參數／依賴／一致性錯誤 |
| 4 | 非預期錯誤（包含 stdout 寫入失敗） |
| 130 | 中斷 |

成功：stdout 一行 JSON、stderr 為空。失敗：stdout 為空、stderr 一行固定標籤 JSON，不含值、路徑、環境、例外文字或 traceback。

## 讀取與驗證順序

1. 驗證參數型別與格式（所有型別皆嚴格檢查，`audit_bundle` 同樣適用）。
2. 以有界讀取（256 KiB、一般檔案、不跟隨 symlink）讀取 `quote_bundle.py`，確認 SHA-256 `ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d` 後才編譯該位元組；再由它驗證入口，由入口驗證另外四個依賴。全部在讀取任何輸入前完成。
3. 讀取 `manifest.json`（入口上限）與 `provenance.json`（64 KiB）原始位元組，**兩者雜湊都比對後**才解碼任何 JSON。
4. 以已驗證的 manifest 位元組解析並驗證，再用固定模組的輔助函式讀取並雜湊 universe 與兩個市場檔各一次，建立與 `offline_ingest.load_manifest_inputs` 相同的 `Inputs`；所有原始檔雜湊皆通過後才解碼 universe／市場。每個檔案只讀一次，同一份 `Inputs` 用於 `prepare_inputs`，不重新載入。
5. 以嚴格 JSON（拒絕重複鍵、NaN、溢位等）解碼 provenance，驗證確切 schema、型別與關係。
6. 全部通過後才呼叫 `prepare_inputs`；輸出 `prepared` 與 `parser_report` 與既有 `inspect` 相同。

## provenance 規則

兩種 schema 都不接受額外鍵；`claims` 必須剛好有 `historical_availability_verified`、`source_authenticity_verified`、`production_deployed`，且值**必須是 `false`**（不接受 `0`）。`manifest_sha256` 必須等於實際驗證的 manifest 摘要。`request_sha256` 只檢查格式（小寫 64 hex）：request 原始位元組不在包內，因此**無法驗證原始 request**，結果中 `request_bytes_verified` 恆為 `false`。

### archived-replay（`quote-bundle-provenance/1`）

鍵：`schema, mode, recorded_at, observation_basis, original_observed_at, request_sha256, manifest_sha256, claims`。`observation_basis` 為 `caller-declared-replay-time`，`original_observed_at` 為 `null`，`recorded_at` 必須是嚴格 6 位小數 UTC `Z` 時間且與 manifest 的 `event.observed_at` 完全相同。輸入編碼可為 `utf8` 或 `legacy-string-base64`。這不宣稱原始觀測時間已知。

### http-capture（`quote-capture-provenance/1`）

鍵：`schema, mode, observation_basis, original_published_at, request_sha256, manifest_sha256, markets, claims`。`observation_basis` 為 `local-receive-clock`，`original_published_at` 為 `null`。`markets` 恰有 `twse`、`tpex`，每個市場恰有 `profile, url, started_at, completed_at, elapsed_ns, status, content_type, body_sha256, body_bytes`：

- 期望的 profile／URL 僅依已驗證 `source_date`（須 ≥ 2009-01-01）決定，採完全相等的字串比較，不做 URL 正規化，不接受重新導向、額外 query、fragment、userinfo 或連接埠：
  - `twse-csv-mi-index/1` → `https://www.twse.com.tw/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date=YYYYMMDD`
  - `tpex-csv-daily-quotes/1` → `https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date=YYYY/MM/DD`
- 市場編碼必須是 `utf8`；`body_sha256` 必須同時等於 manifest 的原始雜湊與實際讀入位元組的雜湊；`body_bytes` 為非布林整數，等於位元組長度且 `0 < n ≤ 8 MiB`。
- `status` 必須是整數 `200`（非布林）；`content_type` 必須是小寫且不含參數的 `text/csv`、`application/csv`、`text/plain` 或 `application/octet-stream`。
- `started_at`／`completed_at` 為嚴格時間戳，且 `twse.started ≤ twse.completed ≤ tpex.started ≤ tpex.completed`；manifest 的 `observed_at` 必須完全等於 `tpex.completed_at`。
- `elapsed_ns` 為非布林整數，範圍 0 到 60,000,000,000（含）。它是單調時鐘時間，**不需**等於牆上時鐘區間，本工具不編造同步證明。

## `verify_bundle` 行程內 API

`verify_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256, required_mode, ctx=None)` 執行與 CLI 相同的驗證，成功時回傳公開的 `VerifiedBundle`（`collections.namedtuple`），欄位為 `result, entry, dependencies, inputs, prepared`：`result` 即 CLI 輸出的結果字典；`entry`／`dependencies` 為已驗證的固定模組；`inputs` 為本次唯一一次讀取並驗證的 `Inputs`；`prepared` 為唯一一次 `prepare_inputs` 的 `Prepared`（`event, rows, report, prepared`）。`audit_bundle(...)` 只是委派給 `verify_bundle(...)` 並取其 `.result`（傳入同一個 `ctx`）；CLI 輸出與所有錯誤不變。不重讀、不重新解析、不重新雜湊，無新增回呼、可變全域或快取；驗證失敗時不回傳任何 `VerifiedBundle`。

限制：這是受信任的行程內 API，不是安全能力；巢狀內容為一般可變物件，並未宣稱深度不可變。CLI 仍為只讀，輸出 `database_write_enforced:false`；之後另行執行的 apply 仍**不受保護**。日後的呼叫者必須直接使用回傳的 `prepared` 內容，**不得依檔名重新讀取**。本次沒有新增 apply／init 或任何資料庫程式碼。

## 成功輸出（`quote-provenance-audit/1`）

鍵：`schema, command, status, mode, observation_basis, manifest_sha256, provenance_sha256, request_sha256, request_bytes_verified, provenance_consistency_verified, database_write_enforced, prepared, parser_report, claims`。其中 `command="audit"`、`status="verified"`、`request_bytes_verified=false`、`provenance_consistency_verified=true`、`database_write_enforced=false`，`claims` 三項皆為 `false`。輸出只含中繼資料、報告與 prepared，不含原始資料。

錯誤 JSON（`quote-provenance-audit-error/1`）鍵：`schema, command(audit|null), status, stage, code`，皆為固定列舉；沒有 partial output 欄位（本工具不寫任何輸出）。

## 測試

`test_provenance_audit.py`（`unittest`）使用真實固定解析器與手寫的小型文字／archive 資料，涵蓋兩種模式的成功案例、與 `inspect` 結果比對、明確模式不符、provenance 欄位／型別／claims 變異矩陣、時間戳／URL／profile／雜湊／大小／MIME／status／編碼拒絕、JSON 前先驗雜湊、重複鍵／NaN／溢位、原始檔竄改／非一般檔／symlink／大小上限、固定模組竄改、環境與網路未被使用、無檔案系統寫入，以及固定標籤錯誤輸出。測試不使用子行程、網路或資料庫。測試中的 http-capture 時間戳全為**模擬**值（變數以 `SIMULATED_` 為前綴），僅供格式與次序檢查；先前階段的 http-capture 驗收樣本來自本機 TLS 模擬，不是交易所實際擷取。測試由 Codex 執行，作者未執行。

### 測試狀態紀錄

- Codex 初次執行：68 個單元測試，僅 `test_inputs_are_read_exactly_once_after_dependency_bootstrap` 失敗；原因是探針正確記錄了 `load_pinned_dependencies` 讀取的 `archive.py`／`quotes.py`／`ingestion.py`／`receipts.py`，而斷言只預期五個輸入檔。正式載入流程無誤。
- 已修正該測試：明確區分依賴讀取與五個輸入讀取（依賴各一次且早於任何輸入讀取；輸入各一次；其餘讀取一律視為失敗），並新增 `verify_bundle` 測試（兩種模式）。
- 修正後的最終結果：**待 Codex 重新執行**；作者未執行任何命令或測試，不宣稱已通過，也未整合資料庫。

## 容器

`Dockerfile` 使用與既有來源包相同的官方基底映像與雜湊鎖定離線 wheel（`requirements.lock`、`wheels/` 由 Codex 預先提供），明確複製 `provenance_audit.py`、`quote_bundle.py`、`offline_ingest.py` 與四個依賴，以 UID/GID 1000 非 root 執行；預設 `ENTRYPOINT python /app/provenance_audit.py`、`CMD --help`。不複製 `quote_capture.py`（本工具沒有 HTTP）、資料或測試，也不使用 `COPY .`。執行時建議唯讀掛載輸入並停用網路。公開發布仍暫停。

## Codex 最終驗收

固定映像內74項單元全部通過，0跳過且無資源警告。14個固定包、3組額外合法語意、45組拒絕與兩模式保留已驗證記憶體資料案例通過；CLI輸出與既有inspect的prepared/report一致。初次68項的一項讀取計數測試失敗已修正，未放寬驗證條件。證據（本機紀錄）、[容器](../../containers/provenance-audit/README.md)。
