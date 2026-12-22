# quote_bundle：既存來源重播匯入包

`quote_bundle.py` 把**已經封存**的 universe 與 TWSE／TPEX 行情檔，封裝成一個可審查、不可覆寫的離線輸入包，格式相容 `offline_ingest.py inspect`。它只是 `offline_ingest.py` 的薄包裝，不重寫解析器、receipt、JSON 或檔案驗證演算法。

本工具**沒有**下載器、爬蟲、資料庫、排程、模型、策略或交易功能，也不宣稱已與任何 API 或爬蟲整合。不做正式環境或效能宣稱。

> **驗收狀態**：Claude Code 實作，Codex 獨立審查並在固定映像內驗證；23 項單元測試全部通過、無跳過與 ResourceWarning。14 組事件皆通過下游 inspect，另有拒絕、競爭及失敗注入驗收。詳見證據（本機紀錄）。

## 需求

- Python 3.11
- Linux（需要 `O_DIRECTORY`、`O_NOFOLLOW`、`dir_fd`、`os.link`；不支援硬連結或 fsync 時會明確失敗，不提供弱化後備）
- 固定執行環境提供 `psycopg2`（僅供固定依賴載入；本工具與測試不連線資料庫）
- 同目錄的 `offline_ingest.py` 與 `dependencies/`（見下）

## 用法

```
python quote_bundle.py build --request PATH --expected-request-sha256 HEX --output DIRECTORY
python quote_bundle.py --help
```

- 三個選項都必填且各只能出現一次；不接受縮寫、`--opt=value` 形式或其他參數，也不讀環境變數或 `.env`。
- 輸入檔路徑相對於 request 檔所在目錄解析，輸入檔不會被修改。
- 成功：stdout 一行 JSON，stderr 為空，結束碼 0。
- 失敗：stderr 一行固定 JSON，stdout 為空；不含 traceback、例外文字、路徑、參數或環境值。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 輸入／參數／依賴錯誤 |
| 3 | 輸出檔案系統錯誤 |
| 4 | 非預期錯誤 |
| 130 | 中斷 |

## Request 範例（`quote-bundle-request/1`）

頂層鍵必須剛好是 `schema, mode, recorded_at, event, universe, markets`。以下均為佔位值：

```json
{
  "schema": "quote-bundle-request/1",
  "mode": "archived-replay",
  "recorded_at": "<YYYY-MM-DDTHH:MM:SS.ffffffZ>",
  "event": {
    "event_id": "<lowercase-uuid>",
    "source_date": "<YYYY-MM-DD>",
    "revision": 1,
    "parent_event_id": null
  },
  "universe": {"path": "universe.json", "sha256": "<64 hex>"},
  "markets": {
    "twse": {"path": "twse.txt", "encoding": "utf8",
             "sha256": "<64 hex of file bytes>", "text_sha256": "<64 hex of UTF-8 text>"},
    "tpex": {"path": "tpex.archive", "encoding": "legacy-string-base64",
             "sha256": "<64 hex>", "text_sha256": "<64 hex>"}
  }
}
```

- `mode` 只接受 `archived-replay`。
- `event` 規則與 `offline_ingest.validate_manifest` 相同（由它驗證）。
- 路徑固定：`universe.json`；`twse.txt`／`tpex.txt`（`utf8`）或 `twse.archive`／`tpex.archive`（`legacy-string-base64`）。不接受 URL 或額外 metadata。
- request 上限 64 KiB，並在 JSON 解碼**之前**先比對 `--expected-request-sha256`（小寫 64 hex）。

## 三種時間的意義

1. **交易日（`event.source_date`）**：行情所屬的交易日。
2. **重播宣告時間（`recorded_at`）**：呼叫端宣告的「本次重播」時間，會原樣寫入 manifest 的 `observed_at`。它是**呼叫端自行宣告**的時間，**未經獨立驗證的時鐘**，不是原始擷取或公告時間。
3. **原始觀測時間**：**未知**。provenance 以 `original_observed_at: null` 明確記錄，不可推定為當年公告時間或真實 point-in-time。

## 輸出

輸出目錄恰好五個檔案：`universe.json`、`twse.(txt|archive)`、`tpex.(txt|archive)`、`provenance.json`、`manifest.json`。

- universe 與市場檔案**逐位元組保留**（不正規化換行、不重新 pickle）。不複製 request（可能含原始路徑）。
- `manifest.json`：`offline-quote-input/1`，`event` 為四個欄位加 `observed_at=recorded_at`；以 `sort_keys=True, ensure_ascii=True, indent=2, allow_nan=False` 序列化並附結尾換行。雜湊來自保存的原始位元組。不含 provenance 欄位。
- `provenance.json`（`quote-bundle-provenance/1`）：`mode`、`recorded_at`、`observation_basis="caller-declared-replay-time"`、`original_observed_at=null`、`request_sha256`、`manifest_sha256`，以及三個皆為 `false` 的 `claims`（`historical_availability_verified`、`source_authenticity_verified`、`production_deployed`）。
- sidecar 綁定 request 與 manifest，其雜湊不放進 manifest（避免循環）。**`offline_ingest.py inspect` 會忽略此 sidecar，下游不會強制檢查 provenance**，請勿宣稱下游已強制執行。

成功 JSON（`quote-bundle-result/1`）含 `request_sha256`、`manifest_sha256`、`provenance_sha256`、`prepared`、`parser_report`、`claims`。錯誤 JSON（`quote-bundle-error/1`）含 `command`（`build` 或 `null`）、`stage`、`code`（固定列舉）與 `output_may_be_partial`。

## 發布與失敗協定

Linux 本機可信檔案系統；不防禦惡意者替換上層目錄。

1. 所有輸入雜湊、universe、解析與 receipt 準備完成**之後**才建立輸出；輸出參數僅驗證形狀、從不回顯。
2. 輸出的父目錄必須已存在（不建立父目錄）。以 `os.mkdir(mode=0o700)` 保留新目標；既有檔案／目錄／symlink 一律拒絕且不寫入。同目標並行時只有一個 `mkdir` 成功。
3. 以 `O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC` 開啟目錄描述符，用 `dir_fd` 與 `O_EXCL|O_NOFOLLOW`、模式 `0600` 寫檔；處理部分 `os.write`，逐檔 `fsync`，所有描述符皆於 `finally` 關閉。
4. 先寫 universe、兩個來源檔、provenance；manifest 寫入 `.manifest.pending` 並 fsync，再以 `os.link` 發布為 `manifest.json`（不覆寫），之後只移除 `.manifest.pending` 並 fsync 目錄。不使用 `replace`／`rename`。發布不代表可攜的斷電持久性保證。
5. 保留目錄後若失敗，**不自動刪除、不覆寫、不續寫**，錯誤 JSON 的 `output_may_be_partial` 為 `true`。連結成功後若晚期 fsync 失敗，完整 manifest 可能已存在；`true` 表示請檢查現場，不可假設沒有輸出。保留前失敗與「目標已存在」為 `false`（本次未寫入）。
6. 重複使用同一目標一律被拒絕；請檢查舊目標後改用**新**目標。
7. 成功時恰好五個檔案、目錄 `0700`／檔案 `0600`（umask 可能更嚴格，不會放寬），沒有 `.manifest.pending`。

## 固定來源與釘選

- 入口：同目錄 `offline_ingest.py`，SHA-256 `b6d6763c262c60b9641d8db7b7790cee3216de879a6f6fa4ec148d286f01f6f6`。每次執行都以有界讀取（256 KiB 上限）驗證位元組後，才將**已驗證位元組**編譯並以不同於 `__main__` 的模組名稱執行，`__file__` 為其實際固定路徑；不會從 cwd 匯入同名模組，也不跨次快取。
- 四個固定依賴位於同目錄 `dependencies/`（`archive.py`、`quotes.py`、`ingestion.py`、`receipts.py`），其 SHA-256 常數定義於入口本身，由 `entry.load_pinned_dependencies()` 於執行前驗證。本工具不修改入口或依賴常數。
- 輸入上限同入口：universe 256 KiB、UTF-8 文字 8 MiB、archive 16 MiB。每個來源只讀一次，寫出的就是驗證過的那份位元組。

## 測試

`test_quote_bundle.py`（`unittest`）涵蓋：以真實固定解析器處理手寫的小型 CSV 組合（text／archive／混合結果一致）、位元組與獨立計算的 manifest／provenance 雜湊、建立輸出前的各種拒絕、環境汙染、入口／依賴竄改、既有目標與缺少父目錄、部分寫入、失敗注入（僅用替身模擬檔案系統錯誤）、參數與機密遮蔽。測試不使用網路或資料庫。測試由 Codex 執行。

測試檔案讀取已改用 `pathlib.Path.read_bytes`；修正後在最終映像內重跑 23 項全部通過且無資源警告。正式封裝程式未因這次測試修正而改動。

## 容器

[容器建置與執行說明](../../containers/source-bundle/README.md)提供固定官方基底、離線 wheel 與九檔建置情境。映像已由 Codex 實際建置；預設入口建立的包可由同一映像中的 `offline_ingest.py inspect` 讀取，沒有掛載主機程式替代映像內程式。

輸入唯讀掛載、輸出父目錄需預先存在且允許 UID/GID 1000 寫入；新輸出目錄不得已存在。執行使用唯讀根目錄與停用網路，不連線資料庫。
