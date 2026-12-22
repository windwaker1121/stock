> **驗收更新：** Codex已完成固定映像90項單元、8包／5合法變體／71拒絕與3組記憶體資料保留驗收；下列作者交付時未執行的說明屬歷史紀錄。詳見證據（本機紀錄）。

# provenance_audit_v2：七檔 v2 擷取包的離線只讀核對

> **驗證狀態**：程式、測試與本文由 Claude Code 撰寫，作者**未執行任何命令或測試**，也沒有連網、連資料庫或修改既有模組。不宣稱任何執行結果；驗收由 Codex 獨立進行，在其回報前不應視為已通過。
>
> **初次單元測試紀錄**（`initial-unit.log`）：88 項中 1 個斷言失敗、19 個 subtest 錯誤，皆為測試契約問題（非實作問題）。已修正測試：(1) pin 竄改測試改以呼叫者 `ctx` 分類實際的 `BundleFailure`／`CliFailure`，仍保留「未讀任何資料檔」與固定代碼斷言；(2) 欄位型別矩陣改用可 JSON 表示的錯誤型別，`bytes` 另以直接的 schema API 測試涵蓋；(3) BOM 因被保留而使文字雜湊與 receipt 不同，故編碼等價比較只用相同正規化位元組，BOM 另測（receipt／payload 改變、解析列與數量相等）。**修正後尚未重新執行**，待 Codex 重跑。

`provenance_audit_v2.py` 只接受 `quote_capture_v2` 產出的**七檔包**（`manifest.json`、`provenance.json`、`universe.json`、`twse.http.bin`、`tpex.http.bin`、`twse.txt`、`tpex.txt`）。它是**獨立的 v2 工具**：不匯入、不修補 v1 `provenance_audit.py`，**沒有自動 v1 後備**；v1 套件（`quote-capture-provenance/1`、`archived-replay`）會被拒絕，v1 auditor 仍維持封存。不連 HTTP、不讀環境變數／`.env`、不連資料庫、不寫任何檔案、不改寫 parser。

## 限制聲明

- 這是**內部一致性檢查**：不證明來源真實性、歷史可得性、point-in-time 或可信時間戳。
- `request_sha256` 只檢查格式（小寫 64 hex）；請求原位元組不在包內，故 `request_bytes_verified` 恆為 `false`。
- 兩個預期雜湊（manifest、provenance）由**呼叫者提供**，並非可信根。
- v2 的**資料庫寫入強制尚未實作**，`database_write_enforced` 恆為 `false`；本工具不保護之後另行執行的任何 apply，也不修改主機上的原資料庫或既有 apply。

## CLI

```
python provenance_audit_v2.py audit --manifest PATH --expected-manifest-sha256 HEX \
    --expected-provenance-sha256 HEX --require-mode http-capture
python provenance_audit_v2.py --help
```

- 四個旗標皆必填、各一次；嚴格手寫解析，不接受縮寫、`--opt=value`、重複或多餘參數；無預設模式。
- `--manifest` 檔名須為 `manifest.json`、非空、不含 NUL；雜湊須為小寫 64 hex；模式須恰為 `http-capture`。以上全在載入任何模組前驗證，其他檔案固定為同目錄的兄弟檔。
- `--help` 不載入模組、不做任何檔案讀取。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功（stdout 一行 JSON、stderr 空） |
| 2 | 輸入／參數／固定模組／provenance／codec 錯誤 |
| 4 | 非預期錯誤，含 stdout 寫入失敗（stderr 為固定標籤） |
| 130 | 中斷（僅 CLI 遮蔽；API 直接傳播 `KeyboardInterrupt`） |

## 固定模組

- `quote_bundle.py`：SHA-256 `ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d`（再固定入口 `offline_ingest.py`，其固定四個依賴）。
- `wire_encoding.py`：SHA-256 `0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5`，只用 `parse_content_type`、`normalize_body`、`WireEncodingError`。
- 每次呼叫都以新鮮、有界（≤256 KiB）、一般檔案、禁 symlink 的方式讀取 → 雜湊 → `compile` → 才執行；不以名稱匯入，忽略 `sys.modules`。入口、四依賴與 wire codec 全在讀取任何資料檔前載入。
- 私有耦合（pin 變更時須重審）：`quote_bundle.load_entry`／`BundleFailure`；入口的 `read_bounded_file`、`strict_json_loads`、`validate_manifest`、`parse_universe_bytes`、`prepare_inputs`、`load_pinned_dependencies`、`_parse_observed_at`、`Inputs`、`MarketInput`、`CliFailure`。
- `capture_v2_reference.py` 僅是 schema 參考，**不 pin、不載入**。

## 讀取與驗證順序

1. 驗證參數 → 載入固定模組與四依賴。
2. 以入口的 `read_bounded_file` 讀取 `manifest.json`、`provenance.json`（各 ≤64 KiB），**兩個雜湊都比對後**才解析任何 JSON。
3. 由已驗證的 manifest 位元組驗證 manifest（不呼叫 `load_manifest_inputs`，避免重讀）：`offline-quote-input/1`、`source_date ≥ 2009-01-01`、兩市場皆 `utf8` 且路徑為 `twse.txt`／`tpex.txt`、universe 為 `universe.json`。
4. 驗證 provenance 的 schema、型別、關係（見下）。
5. 依序各讀一次 `universe.json`（≤256 KiB）、`twse.http.bin`、`tpex.http.bin`、`twse.txt`、`tpex.txt`（各 ≤8 MiB）；全部原始檔雜湊與長度核對完畢**之後**才解碼。
6. 解析 universe（一次）；對每個市場以原始 wire 與原始 header 呼叫 `normalize_body` **一次**；`decoded.utf8` 須與保留的文字**位元組完全相同**（不只比雜湊）。不猜測、不後備、不取代字元、不處理 BOM／換行。
7. 以同一批保留位元組建構 `Inputs`／`MarketInput`，`prepare_inputs` 恰好一次。其後不再讀取、解析或寫入。

## provenance（`quote-capture-provenance/2`）

頂層恰八鍵：`schema, mode, observation_basis, request_sha256, manifest_sha256, original_published_at, markets, claims`。`mode=http-capture`、`observation_basis=local-receive-clock`、`original_published_at=null`；`manifest_sha256` 等於實際摘要；三個 claims（`historical_availability_verified`、`source_authenticity_verified`、`production_deployed`）必須是 `false`（不接受 `0`）。`markets` 恰有 `twse`、`tpex`。

每個市場記錄恰 16 鍵：`profile, url, started_at, completed_at, elapsed_ns, status, content_type_header, content_type, charset, codec, wire_path, wire_sha256, wire_bytes, text_path, text_sha256, text_bytes`。

- profile：`twse-csv-mi-index/2`、`tpex-csv-daily-quotes/2`。URL 依 `source_date` 完全相等比較（不正規化、不接受別名）：
  - `https://www.twse.com.tw/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date=YYYYMMDD`
  - `https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date=YYYY/MM/DD`
- `status` 為整數（非布林）`200`；`wire_path=<m>.http.bin`、`text_path=<m>.txt`；沒有舊的 `body_sha256`／`body_bytes`。
- `wire_bytes`／`text_bytes` 為整數（非布林）、1..8388608，且等於實際長度；`wire_sha256`／`text_sha256` 為小寫 64 hex 且等於實際摘要。manifest 的 `sha256` 與 `text_sha256` 兩者都必須等於正規化文字的摘要。
- `content_type_header`：必填，ASCII、1..256，須通過 codec 的 `parse_content_type`；`content_type`（小寫 MIME）、`charset`（`null`／`utf-8`／`ms950`）、`codec`（`utf-8`／`cp950`）須**完全等於**解析後的標準值。header 無效即固定輸入錯誤，**沒有 null 後備**；缺 charset 視為 UTF-8，`big5` 等一律拒絕。若位元組同為合法 UTF-8 與 CP950，錯誤宣告無法偵測。
- 時間戳：UTC、6 位小數、`Z`、合法日曆；`twse.started ≤ twse.completed ≤ tpex.started ≤ tpex.completed`；manifest `event.observed_at` 必須等於 `tpex.completed_at`。`elapsed_ns` 為整數 0..60,000,000,000，與牆鐘區間**無須相等**。不使用目前時間、伺服器 `Date` 或 PIT 證明。
- CP950 可有多種位元組對應同字（如 `a2cc`／`a451`）：wire 不改寫，但 `wire_sha256` 必須對應實際 wire。

## Python API

```python
VerifiedBundle = namedtuple("VerifiedBundle", "result entry dependencies inputs prepared")  # 不可變
verify_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256, required_mode, ctx=None) -> VerifiedBundle
audit_bundle(...) -> verify_bundle(...).result
main(argv=None) -> int
```

與 v1 公開形狀相同。`prepared` 是同一次解析的 `Prepared(event, rows, report, prepared)`，後續包裝可直接提交而不重讀檔案；`result["prepared"]`／`["parser_report"]` 與其為同一物件。這是受信任的行程內 API，巢狀資料為可變物件，不是安全能力。呼叫者提供的 `ctx` 會保留其 `command`，並需有可寫的 `command, stage, bundle, entry, codec`；預設使用內部新的 `_Ctx`。

## 成功輸出（`quote-provenance-audit/2`）

鍵：`schema, command, status, mode, observation_basis, manifest_sha256, provenance_sha256, request_sha256, request_bytes_verified, provenance_consistency_verified, wire_text_binding_verified, database_write_enforced, prepared, parser_report, claims`。其中 `command=audit`、`status=verified`、`request_bytes_verified=false`、`provenance_consistency_verified=true`、`wire_text_binding_verified=true`、`database_write_enforced=false`，claims 三項皆 `false`。不含 wire 位元組。

## 錯誤（`quote-provenance-audit-error/2`）

stderr 一行，鍵 `schema, command(audit|null), status, stage, code`，值只來自固定白名單；不含路徑、header、本文或例外文字。沿用 v1 白名單，另增 `decode_failed`、`utf8_too_large`、`wire_text_mismatch`。

- 階段：`arguments, dependencies, manifest, provenance, universe, twse, tpex, decode, parse, prepare, output, internal`。
- 主要對應：header 不被 codec 接受 → `provenance/schema_invalid`；記錄與 header／實際位元組不符 → `provenance/provenance_mismatch`；模式不是 `http-capture` → `provenance/mode_mismatch`；wire 解碼失敗 → `decode/decode_failed`；UTF-8 超過 8 MiB → `decode/utf8_too_large`；解碼結果與保留文字不同 → `decode/wire_text_mismatch`；manifest 不符 v2 條件（日期、非 utf8、路徑）→ `manifest/schema_invalid`；parser 拒絕 → `parse/parse_*`。
- 任何不在白名單的標籤一律變成 `internal/unexpected`（結束碼 4）。固定例外類別以已載入的固定物件判斷，不信任同名類別。

## 測試與容器

`test_provenance_audit_v2.py`（`unittest`）使用真實固定的 bundle／入口／parser／codec，只以假檔與觀察用 patch，無 HTTP、資料庫或子行程；涵蓋 UTF-8／MS950／混合／BOM 成功案例、`a2cc`／`a451`、欄位型別／布林／數量／雜湊／路徑／header 標準化／profile／URL／時間／schema 矩陣、讀取次序與次數、先雜湊後解碼、wire／text 綁定與 8 MiB 上限、UTF-8 膨脹、pin 竄改／缺失／來源無效／`sys.modules` 汙染、無環境／網路／寫入，以及保留的 `Inputs`／`Prepared` 在磁碟被改後仍不變。測試中的時間戳均為**模擬**值。作者未執行。

`Dockerfile`：與 `quote_capture_v2` 相同的官方基底（`python:3.11.16-slim-trixie@sha256:e41613d4…b41e`）與雜湊鎖定離線 wheel 安裝（`requirements.lock`、`wheels/` 由 Codex 提供；`--network=none`、`--require-hashes`、`--only-binary=:all:`）；僅明確 `COPY` `provenance_audit_v2.py`、`wire_encoding.py`、`quote_bundle.py`、`offline_ingest.py` 與四個依賴；`USER 1000:1000`；`PYTHONDONTWRITEBYTECODE=1`、`PYTHONUNBUFFERED=1`；`ENTRYPOINT python /app/provenance_audit_v2.py`、`CMD --help`。不含擷取程式、`capture_v2_reference`、測試、資料或憑證。建議以唯讀方式掛載輸入並停用網路。
