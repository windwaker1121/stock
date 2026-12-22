# quote_capture：單次雙市場行情擷取

`quote_capture.py` 執行**一次**擷取：依固定 profile 先後請求 TWSE 與 TPEX 各一個 CSV，保存原始位元組與本機接收時間，交給固定解析器查核後，以既有發布流程輸出可被 `offline_ingest.py inspect` 讀取的輸入包。它不是常駐程式，沒有排程、重試、續傳、資料庫、策略或交易功能，也不是通用爬蟲框架。

> **驗證狀態**：作者**沒有執行**任何指令、測試、網路請求或資料庫操作；本檔所述行為皆來自閱讀程式碼與固定模組，尚待 Codex 獨立測試。**沒有**對真實 TWSE／TPEX 端點做過任何驗證，不可據此宣稱網站現況相容。測試中的 HTTP 回應與時鐘全是**模擬**，其時間戳不是真實取得時間。

## 用法

```
python quote_capture.py capture --request PATH --expected-request-sha256 HEX --output DIR --allow-network
python quote_capture.py --help
```

- 四個選項都必填，各只能出現一次；`--allow-network` 必須逐字出現且不帶值，缺少時在載入任何固定模組或發出 HTTP 之前即失敗。
- 不接受縮寫、`--opt=value`、未知選項；沒有指定 host、proxy、憑證、時區、逾時、重試或時鐘的選項或環境變數，也不讀 `.env`。
- 成功：stdout 一行 JSON、結束碼 0。失敗：stderr 一行固定標籤 JSON，不含值、路徑、回應內容、HTTP 原因或例外文字。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 輸入／參數／依賴／解析錯誤 |
| 3 | 輸出檔案系統錯誤 |
| 4 | 非預期錯誤（含成功後 stdout 寫入失敗） |
| 5 | 傳輸或時鐘錯誤 |
| 130 | 中斷 |

## Request（`quote-capture-request/1`）

頂層鍵剛好是 `schema, event, universe`；`event` 剛好四鍵 `event_id, source_date, revision, parent_event_id`；`universe` 剛好 `{"path": "universe.json", "sha256": "<64 hex>"}`。`universe.json` 相對於 request 所在目錄。request 上限 64 KiB，並在 JSON 解碼**之前**比對 `--expected-request-sha256`。`source_date` 須 ≥ 2009-01-01（不支援更舊端點）。事件／股票池以既有 `validate_manifest`（佔位雜湊與有效時間）及 `parse_universe_bytes` 在 HTTP **之前**驗證。

## 固定來源 profile（僅此兩個）

| profile | 主機 | 路徑 |
| --- | --- | --- |
| `twse-csv-mi-index/1` | `www.twse.com.tw` | `/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date=YYYYMMDD` |
| `tpex-csv-daily-quotes/1` | `www.tpex.org.tw` | `/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date=YYYY/MM/DD` |

固定 HTTPS 443、`http.client.HTTPSConnection`（應用程式不設 proxy，也不讀應用層憑證覆寫）。TLS context 由程式明確建立：`ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)`，`CERT_REQUIRED`、`check_hostname=True`，不降低協定或 cipher，並且只以 `load_verify_locations(cafile='/etc/ssl/certs/ca-certificates.crt')` 載入**固定的 Debian/Linux 映像信任路徑**；不使用 `ssl.create_default_context`／`load_default_certs`，因此不套用 `SSL_CERT_FILE`／`SSL_CERT_DIR` 與 `SSLKEYLOGFILE`（不寫 TLS key log）。此處不宣稱完全不受標準庫或 OpenSSL 的任何環境行為影響，僅表示應用層沒有 proxy／憑證覆寫，且 CA 與 key log 設定皆為明確指定。CA 檔不存在或無法載入時以既有錯誤處理關閉失敗（`transport_failed`）。參考 <https://docs.python.org/3.11/library/ssl.html>。每市場 GET 一次，先 TWSE 後 TPEX，固定標頭 `Accept: text/csv`、`Accept-Encoding: identity`、`User-Agent: stock-research-quote-capture/1`；無認證、cookie、referer；不轉址、不重試。

## HTTP 讀取限制

- 狀態必須恰為整數 200。`Content-Type` 必填：`text/csv`、`application/csv`、`text/plain`、`application/octet-stream`（不分大小寫），至多一個 `charset=utf-8|utf8`（可加引號），不接受其他參數；缺少或 HTML 皆拒絕。
- `Content-Encoding` 只能缺少或 `identity`；`Transfer-Encoding` 只能缺少或 `chunked`，且不可與 `Content-Length` 並存。上述四個標頭重複（不分大小寫）即拒絕。
- `Content-Length` 選填，須為正規十進位非負整數；有提供則實收位元組必須相等。內文上限 8 MiB（不論標頭），空內文拒絕；不解壓縮、不猜編碼。以 `read1`（每次 ≤ 64 KiB，讀 cap+1 偵測超量）讀取，並在所有結果（含錯誤、中斷）關閉 response 與 connection。
- 回應標頭與原因字串不保存。

## 時間語意與逾時限制

- `started_at`／`completed_at` 取自本機 `datetime.now(timezone.utc)`（六位小數 `Z`），`elapsed_ns` 取自本機 `monotonic_ns`。這是**本機時鐘觀測**，不是可信時間戳，也不是來源公告時刻；從不使用伺服器 `Date` 或請求的交易日充當觀測時間。
- 整批 `observed_at` = 第二市場（TPEX）`completed_at`。
- 拒絕非 UTC／naive 時間、負的耗時、墜入倒退的牆鐘（含兩市場之間）；須 `started ≤ completed` 且 `第一市場 completed ≤ 第二市場 started`。
- socket／連線逾時 30 秒；每市場有 60 秒**軟性**預算：在每個阻塞階段與每次讀取前後檢查，並把 socket 逾時降為剩餘時間（≤ 30 秒）。**DNS 解析、TLS 握手與作業系統排程可能超過預算，這不是硬性全域期限。**

## 輸出

五個檔案：`universe.json`、`twse.txt`、`tpex.txt`、`provenance.json`、`manifest.json`。兩份內文與 universe 逐位元組保留（解碼為嚴格 UTF-8，BOM 留在字串內、位元組不正規化）。兩個市場都收到並由固定解析器驗證日期、結構與選取值**之後**才建立輸出。manifest 為 `offline-quote-input/1`（沿用固定 canonical JSON），最後以既有不覆寫協定發布。

`provenance.json`（`quote-capture-provenance/1`）：`mode=http-capture`、`observation_basis=local-receive-clock`、`request_sha256`、`manifest_sha256`、`original_published_at=null`、`markets.{twse,tpex}`（`profile, url, started_at, completed_at, elapsed_ns, status=200, content_type`（正規化 MIME）`, body_sha256, body_bytes`）與三個皆為 `false` 的 `claims`（`historical_availability_verified`、`source_authenticity_verified`、`production_deployed`）。HTTP 200 或 TLS 成功**不是**歷史真實性證明。**下游 `offline_ingest.py` 目前忽略 provenance，不強制檢查。**

成功 JSON `quote-capture-result/1`：`command=capture`、`status=created`、`request_sha256`、`manifest_sha256`、`provenance_sha256`、`prepared`、`parser_report`、`claims`。錯誤 JSON `quote-capture-error/1`：`command`、`stage`、`code`（固定列舉）、`output_may_be_partial`。

## 失敗協定

- 請求、universe、固定依賴、輸出預檢（既有檔案／目錄／懸空 symlink、父目錄不存在）皆在 HTTP 之前拒絕；預檢為盡力而為，信任本機父目錄，不宣稱防禦惡意祖先目錄。最終仍由既有發布流程以 `mkdir` 獨占保留，以關閉並行競爭。
- 保留輸出後才失敗（含成功後 stdout 寫入失敗）時，`output_may_be_partial=true`；**不自動刪除、不覆寫、不重試、不續傳**。保留前失敗為 `false`。第二市場失敗不會建立任何輸出。

## 釘選與私有依賴耦合

- `quote_bundle.py` SHA-256 `ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d`：以有界、一般檔案、不跟隨 symlink 的讀取驗證後，每次執行重新載入（與 `bundle.load_entry` 同一模式）；再由其載入並驗證 `offline_ingest.py` 與四個依賴（共五個既有釘選）。不修改任何釘選模組。
- **維護耦合（刻意且須披露）**：本工具直接使用已釘選 `quote_bundle.py` 的私有函式（`_publish`、`_canonical_json_bytes`、`_check_output_arg`）與其 context 慣例（`entry/stage/reserved/command`），以及入口的 `strict_json_loads`、`read_bounded_file`、`parse_universe_bytes`、`validate_manifest`、`Inputs`、`MarketInput`、`prepare_inputs`。任何釘選更新都需重新審查本檔。

## 測試

`test_quote_capture.py`（`unittest`）使用真實固定入口／解析器／發布流程，只注入 HTTP 連線與兩個時鐘函式。所有 HTTP 結果與時間戳皆為**合成模擬**，不代表真實擷取。涵蓋：URL 與日期邊界、HTTP 前的各種拒絕、環境汙染、狀態／MIME／編碼／重複標頭／長度／截斷／空／過大、chunked 與無長度、逐讀取期限與時鐘倒退（含市場之間）、第二市場失敗、解析器日期不符、發布失敗與 stdout 失敗的 `output_may_be_partial`、既有目標不變、不回顯機密。**作者沒有執行這些測試**，由 Codex 獨立執行。

## 容器

`Dockerfile` 沿用既有容器的官方基底與鎖定／離線 wheel，只明確複製 `quote_capture.py`、`quote_bundle.py`、`offline_ingest.py` 與四個依賴，以 UID/GID 1000 執行，`ENTRYPOINT python /app/quote_capture.py`、`CMD --help`。不複製資料或測試。已由 Codex 建置並在映像內驗證；見[容器說明](../../containers/quote-capture/README.md)。

## Codex 驗收

固定映像內32項單元全通過、0跳過且無資源警告；實際本機 TLS 傳輸5組成功／14組拒絕通過，5組輸出皆可由下游 inspect 讀取。這是斷網容器內的模擬來源，未驗證交易所現況。完整證據（本機紀錄）。
