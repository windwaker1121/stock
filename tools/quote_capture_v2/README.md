# quote_capture_v2：TWSE／TPEX 行情擷取（v2）

> **測試狀態：** Claude Code實作，Codex已完成固定映像45項單元、8組本機TLS成功／21拒絕及映像入口驗收。詳見證據（本機紀錄）。

v2 是**獨立的新程式**，不匯入、不修補 v1 `quote_capture.py`。v1 與 v1 的 provenance/1 套件**不相容**，v1 auditor 會拒絕 schema 2。

## 範圍

- 單次執行：依序對固定的 TWSE 與 TPEX 各發一次 HTTPS GET，保存**原始 wire 位元組**，並以固定共用 codec 轉成 UTF-8 文字，交給固定的舊 parser／收據準備，最後以固定 publisher 發布七檔 bundle。
- 不是常駐程式、排程器或通用爬蟲；沒有 audit、apply、資料庫功能；不新增框架、自動重試或設定開關。
- **尚未實作：v2 audit 與 v2 apply，為後續工作。** 在它們完成前，不能宣稱任何既有 gate 保護了 v2 套件。既有 v1 entry 的 `inspect` 可解析 manifest 但不看 provenance；v1 auditor 會拒絕 `quote-capture-provenance/2`。

## CLI

```
python quote_capture_v2.py capture --request PATH --expected-request-sha256 HEX --output DIR --allow-network
python quote_capture_v2.py --help
```

- 參數與 v1 相同（僅檔名不同）：四個旗標都必填且不可重複，未知或縮寫旗標、`--opt=value` 形式一律 `usage_error`；必須明確給 `--allow-network`。
- 不接受端點、環境變數、CA、proxy 的覆寫。
- 請求 schema 仍為 `quote-capture-request/1`；`event.source_date` 須 ≥ 2009-01-01。請求檔以有界讀取並驗證 SHA-256（與 v1 相同），universe 檔另驗證雜湊。

結束碼：0 成功、2 輸入／依賴／parser／解碼、3 檔案系統、4 非預期、5 傳輸／時鐘、130 中斷。錯誤只輸出一行固定標籤 JSON（`quote-capture-error/2`），不含例外文字、路徑、標頭、本文或環境值。

## HTTP 契約（沿用 v1）

- `ssl.SSLContext(PROTOCOL_TLS_CLIENT)`、`CERT_REQUIRED`、`check_hostname=True`、固定 CA 檔 `/etc/ssl/certs/ca-certificates.crt`；不用 `create_default_context`，不讀 `SSL_CERT_FILE`／`SSL_CERT_DIR`／`SSLKEYLOGFILE`。
- HTTPS 443、每市場一次 GET（先 TWSE 後 TPEX），無認證、無重導、無 proxy、無重試。請求標頭：`Accept: text/csv`、`Accept-Encoding: identity`、`User-Agent: stock-research-quote-capture/2`。
- 只接受 status 200。重複的 `Content-Type`／`Content-Encoding`／`Content-Length`／`Transfer-Encoding` 一律拒絕；`Content-Encoding` 只能缺省或 `identity`；`Transfer-Encoding` 只能缺省或 `chunked`，且不可與 `Content-Length` 並存；`Content-Length` 須為正規非負十進位且 ≤ 8 MiB，並與實際長度完全相符。以 `read1` 每次 ≤ 64 KiB 讀取，wire 不得為空。標頭名稱與值的大小寫／空白正規化與 v1 相同。
- 每個市場 30 秒阻塞逾時，另有 60 秒**軟性**單調時鐘預算：在各階段與每次讀取前後檢查，**不是硬性期限**（DNS、TLS 握手與排程可超過）。不假設牆鐘與單調時間經過量相等。
- 任何失敗都會關閉 response 與連線。

### Content-Type（v2 擴充）

`Content-Type` **必填**。解析只交給固定共用 codec 的 `parse_content_type`，本程式不重寫其規則。接受四種 MIME（`text/csv`、`application/csv`、`text/plain`、`application/octet-stream`），charset 可省略（視為 UTF-8）、`utf-8`／`utf8`，或 `ms950`／`cp950`（對應 Python `cp950`）。`big5`、其他 charset、額外或重複參數、空值、超過 256 字元、非 ASCII 或控制字元，一律拒絕。缺少標頭或 codec 解析失敗都是固定的 `content_type_rejected`（結束碼 5），**沒有 null 後備、沒有自動偵測、沒有 fallback**，且在讀取本文之前拒絕。

## wire → 文字

1. 每個回應收到後，**精確保留原始 wire 位元組**。
2. 兩個市場都收到後，各以 `normalize_body(raw, 原始 Content-Type)` 呼叫**恰好一次**（嚴格解碼再嚴格編成 UTF-8）。
3. 不移除 BOM、不改換行、不做 Unicode 正規化，也不要求 CP950 往返相等（`a2cc` 與 `a451` 都解成「十」，wire 保持原樣）。
4. 固定舊 entry 的 `prepare_inputs` 以 normalized 文字（`encoding: utf8`）**恰好呼叫一次**，且在建立輸出目錄之前。

錯誤對應（固定白名單）：`decode_failed`（UTF-8／CP950 解碼失敗）→ 結束碼 2；`utf8_too_large`（UTF-8 超過 8 MiB）→ 2；wire 過大 `body_too_large` 與 `body_empty` → 5；其餘任何碼一律為固定標籤，不轉出任意例外、標頭、本文或路徑字串。wire 與 UTF-8 各自上限 8 MiB，固定、不可覆寫。

## 七個檔案

`universe.json`、`twse.http.bin`、`tpex.http.bin`、`twse.txt`、`tpex.txt`、`provenance.json`、`manifest.json`

- `*.http.bin`：原樣 wire 位元組；`*.txt`：normalized UTF-8。
- 以固定 `quote_bundle._publish` 發布六個非 manifest 檔後，最後以暫存檔 `os.link` 原子發布 `manifest.json`；目錄 0700、檔案 0600、fsync、不覆寫、不續傳、不刪除。
- 輸出目錄於 HTTP 前預檢（已存在即拒絕）；競爭時以 `mkdir` 為準。保留區之後的失敗 `output_may_be_partial` 為 `true`，之前為 `false`；成功後 stdout 寫入失敗也保守回報 `true`（與 v1 相同）。

## Schema

- 結果 `quote-capture-result/2`：鍵與 v1 相同（`schema, command, status, request_sha256, manifest_sha256, provenance_sha256, prepared, parser_report, claims`）。`prepared`／`parser_report` 反映 normalized 文字；`provenance_sha256` 涵蓋所有 wire／text 綁定。
- manifest `offline-quote-input/1`：`markets.<m>` 為 `{path: "<m>.txt", encoding: "utf8", sha256, text_sha256}`，兩個雜湊皆為 normalized UTF-8 的 SHA-256。
- provenance `quote-capture-provenance/2`，頂層恰好八鍵：`schema, mode, observation_basis, request_sha256, manifest_sha256, original_published_at, markets, claims`。`mode=http-capture`、`observation_basis=local-receive-clock`、`original_published_at=null`；三個 claims 皆為 `false`（歷史可得性、來源真實性、已部署）。
- 每個市場記錄恰好 16 鍵：`profile, url, started_at, completed_at, elapsed_ns, status, content_type_header, content_type, charset, codec, wire_path, wire_sha256, wire_bytes, text_path, text_sha256, text_bytes`。
  - profile：`twse-csv-mi-index/2`、`tpex-csv-daily-quotes/2`（主機、路徑、日期格式與 v1 相同）。
  - `content_type_header`：原始 ASCII 字串、≤256；`content_type`：小寫 MIME；`charset`：`null`／`"utf-8"`／`"ms950"`；`codec`：共用 codec 的值 `"utf-8"`／`"cp950"`。
  - `wire_path = <m>.http.bin`、`text_path = <m>.txt`；wire 的雜湊／長度取自 wire 位元組，text 的取自 UTF-8。MS950 時 wire 與 text 雜湊不同，不宣稱相等。沒有舊的 `body_sha256`／`body_bytes` 欄位。
- bundle 內**不含原始請求位元組**；`request_sha256` 是宣告值（供未來 auditor），實際擷取時由本程式驗證請求檔雜湊。

## 時間語意

時間戳為 UTC、6 位小數、`Z` 結尾，來自**本機**牆鐘與單調時鐘，非可信時間戳，也不是來源發布時間。伺服器 `Date` 與請求日期不當作觀察時間。同一市場內與兩市場間牆鐘不得倒退（`clock_backward`），單調時鐘異常為 `clock_invalid`。`observed_at` 為 TPEX 完成時間。

## 來源與主張範圍

不聲稱 point-in-time、歷史可得性、來源真實性或資料庫強制；`claims` 全為 false。摘要只描述所取得的位元組。若位元組同時為合法 UTF-8 與 CP950，宣告錯誤的 codec 無法被偵測，metadata 只反映標頭宣告。

## 固定模組與耦合

- 固定模組：`quote_bundle.py`（SHA-256 `ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d`，其 pin 了 `offline_ingest.py` 與四個依賴）與新的 `wire_encoding.py`（`0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5`）。**不更動任何 pin。**
- 載入方式：新鮮的、有界（≤256 KiB）、一般檔案、禁 symlink 讀取 → 雜湊 → `compile` → 才執行；不以名稱匯入，忽略 `sys.modules`。兩個 pin 模組都在任何 HTTP 之前載入並驗證。
- 私有 helper 耦合（pin 變更時須重審）：`quote_bundle` 的 `_publish`、`_canonical_json_bytes`、`_check_output_arg`、`load_entry`、`PROVENANCE_NAME`、`BundleFailure`；固定 entry 的 `validate_manifest`、`prepare_inputs`、`MarketInput`、`Inputs` 等；共用 codec 只用 `parse_content_type`、`normalize_body`、`WireEncodingError`。
- 私有接縫名稱 `_new_connection`、`_fetch`、`_check_response`（以及時鐘 `_utc_now`、`_monotonic_ns`）供獨立測試使用；沒有任何正式的測試旗標。`_check_response`／`_fetch` 的 `codec` 參數可省略，省略時重新載入固定 codec。

## 測試與容器

- `test_quote_capture_v2.py`：`unittest`，使用真實的固定 parser／publisher／共用 codec，只以假 HTTP 與假時鐘，無網路、資料庫、shell 或 subprocess。作者未執行；Codex 已獨立執行並通過 45 個測試。
- `Dockerfile`：基底為固定 digest 的 `python:3.11.16-slim-trixie`；以 `RUN --network=none` 離線、`--require-hashes`、`--only-binary=:all:` 從 Codex 建置輔助提供的 `requirements.lock` 與 `wheels/` 安裝，之後 `pip check` 並清除。僅明確 `COPY` 八個必要檔案（新程式、`wire_encoding.py`、`quote_bundle.py`、`offline_ingest.py` 與四個依賴），`USER 1000:1000`，`ENTRYPOINT python /app/quote_capture_v2.py`，`CMD --help`。不含 v1 程式、測試、資料或憑證。
- 狀態：Codex完成固定容器建置、45單元與本機TLS驗收；作者未自行執行。8個成功包包含UTF8、MS950、混合、chunked／無長度與完整BOM/CRLF捕捉。

## 後續

v2 audit 與 apply 尚待實作；v1 工具與 v1 套件和 v2 不相容。

[容器建置與使用](../../containers/quote-capture-v2/README.md)。正式程式未因容器修正改變；原始佔位Dockerfile沒有建置，修正為既有固定base與hash鎖定wheel後才驗收。
