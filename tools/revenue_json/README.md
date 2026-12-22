# 營收 JSON 離線 parser（本機階段）

單檔、僅用 Python 標準函式庫的小型 parser／CLI，檢視**一個市場、一份已保存的月營收 JSON 本文**。無網路、無資料庫、無環境變數、無時鐘、無寫檔，也不呼叫任何時間驗證器。整份輸入全部通過才輸出，否則整份拒絕，沒有部分接受、隔離或去重。

**狀態：已完成本機獨立驗收。** Python3.11.16與3.13.13各98項測試通過，1990列官方樣本逐欄對照、12成功／56拒絕案例與固定容器入口通過。驗收證據（本機紀錄）。不代表PIT或財務結論。

## 輸入格式

原始來源是 **UTF-8 編碼的 JSON**（不是 CSV）。編碼不做猜測：BOM 明確拒絕，非嚴格 UTF-8 拒絕，不嘗試其他編碼。

## API

```python
parse_response(raw, expected_sha256, market, expected_period) -> dict
inspect_file(path, expected_sha256, market, expected_period) -> dict
main(argv=None) -> int
```

- 四個參數皆必填，沒有預設值。
- `raw`：型別必須恰為 `bytes`（不接受 `bytearray` 或子類別）。`parse_response` 為純函式，不做 I/O。
- `expected_sha256`：恰為 64 個小寫十六進位字元的 `str`。
- `market`：恰為 `'twse'` 或 `'tpex'`。
- `expected_period`：`YYYY-MM` 的 `str`，年 `0001`–`9999`、月 `01`–`12`。
- `path`：非空 `str`、不含 NUL，不限制檔名。
- 引數一律在讀檔、解碼、解析之前驗證；失敗拋出 `ParserFailure`（只帶固定的 `stage`／`code`）。
- `inspect_file` 只讀目標檔一次：以 `O_RDONLY|O_NOFOLLOW|O_NONBLOCK` 開啟，必須是一般檔案（拒絕符號連結、FIFO、目錄），以有上限的方式讀取，所有路徑都會關閉 FD，不使用任何寫入旗標。不宣稱防禦惡意的上層目錄（無 sandbox 保證）。
- 函式庫回傳新建、可變的資料，不是權限憑證，也不是經認證的可信包裝。`KeyboardInterrupt` 由函式庫原樣向外傳遞。

處理順序：引數 → 大小 → SHA-256 → BOM／UTF-8 → JSON → 結構 → 逐列語意。**雜湊在解碼與 JSON 解析之前檢查。**

## CLI

```
python revenue_json.py inspect --input PATH --expected-sha256 HEX --market twse|tpex --expected-period YYYY-MM
python revenue_json.py --help
```

四個選項各出現恰一次，不接受 `--opt=value`、縮寫、未知或重複選項，沒有預設值。`--help` 不讀任何輸入。

範例（雜湊為規劃文件中的 TWSE 觀測本文）：

```
python revenue_json.py inspect --input twse.http.bin \
  --expected-sha256 2b189d647b7f4b910a83b171246efbfb5f93e6c4007092a5eeddeaf43a70a219 \
  --market twse --expected-period 2026-11
```

成功時 stdout 輸出單行 JSON（`ensure_ascii`、`allow_nan=False`、鍵排序、緊湊分隔、結尾換行），結果完整建構後才寫出。失敗時 stdout 無輸出，stderr 輸出單行 JSON，鍵只有 `schema`（`revenue-observation-error/1`）、`command`（`inspect` 或 `null`）、`status`（`error`）、`stage`、`code`；**絕不包含輸入內容、路徑、公司資料、欄名或例外文字。**

### 結束碼

| 碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 引數、輸入、雜湊、JSON、schema、日期、數值、重複等驗證失敗 |
| 4 | 非預期錯誤或輸出失敗（輸出失敗時 stdout 可能已有部分內容） |
| 130 | 中斷（KeyboardInterrupt） |

### 錯誤碼（每種失敗一個標準 code）

| stage | code |
| --- | --- |
| argument | `invalid_argument` |
| input | `input_unreadable`、`input_not_regular`、`input_empty`、`input_too_large` |
| hash | `hash_mismatch` |
| encoding | `bom_present`、`utf8_invalid` |
| json | `json_invalid`、`json_duplicate_key`、`json_nonfinite`、`json_numeric_token`、`json_too_deep`、`json_surrogate` |
| schema | `top_level_not_array`、`array_empty`、`too_many_rows`、`row_not_object`、`key_mismatch`、`cell_not_string`、`string_too_long` |
| identity | `company_code_invalid`、`duplicate_company_period` |
| date | `period_invalid`、`report_date_invalid`、`period_mismatch` |
| numeric | `monthly_revenue_invalid`、`monthly_revenue_too_long` |
| internal | `unexpected`、`interrupted` |
| output | `output_failed` |

不在表內的標籤一律由 CLI 淨化為 `internal`／`unexpected`（結束碼 4）。

## 限制（工程提議，非來源證據）

| 項目 | 限制 |
| --- | --- |
| 整份本文 | 1 – 8,388,608 bytes（含） |
| 列數 | 1 – 20,000（空陣列拒絕；列數先於逐列內容與重複檢查） |
| 每個字串 | 至多 16,384 UTF-8 bytes |
| 月營收位數 | 至多 64（不含負號） |

API 與 CLI 使用相同限制。深層巢狀（`RecursionError`）與 JSON／Unicode 的 `ValueError` 皆轉為固定標籤（結束碼 2），不輸出 traceback。

## 嚴格 JSON 規則

- 任何位置的重複鍵、`NaN`／`Infinity`、尾隨資料、未配對代理字元（字串與鍵）皆拒絕。
- 任何 JSON 數字記號（整數、小數、指數，含超大整數與極大指數）直接拒絕為 `json_numeric_token`，不轉成 float 或無上限整數。
- 頂層必須是非空陣列；每列必須是恰含下列 14 個鍵的物件；每個值必須是字串（布林、null、陣列、物件、數字皆無效）。

14 個鍵：`出表日期`、`資料年月`、`公司代號`、`公司名稱`、`產業別`、`營業收入-當月營收`、`營業收入-上月營收`、`營業收入-去年當月營收`、`營業收入-上月比較增減(%)`、`營業收入-去年同月增減(%)`、`累計營業收入-當月累計營收`、`累計營業收入-去年累計營收`、`累計營業收入-前期比較增減(%)`、`備註`。

## 觀測 profile 與日曆規則

此為**窄觀測 profile**，不是官方保證，也不涵蓋所有歷史發行人代號。

- `公司代號`：恰 4 個 ASCII 數字，保留前導零；不 trim、不轉 `int`、不改大小寫、不過濾股票母體。
- `資料年月`：恰 5 個 ASCII 數字＝民國年 `001`–`999` ＋ 月 `01`–`12`；西元年 ＝ 民國年 ＋ 1911（`999` → 2910）。必須等於明確的 `expected_period`，否則整份拒絕。
- `出表日期`：恰 7 個 ASCII 數字＝民國年 `001`–`999` ＋ MMDD，須為真實日曆日（`0890229` → 2000-02-29 有效；`0900229` 拒絕；`1130229` 有效；`1150229` 拒絕；`000` 年拒絕）。
- 出表日期可早於或晚於資料年月，同檔各列可不同（例如資料年月 `11512` 搭配出表日期 `1160110` 合法）；不推論公告時間、不相對現在時間判斷、不強制統一。
- 拒絕非 ASCII 數字、全形數字、空白與其他格式，不猜測。
- 同一市場內任何重複的 (公司代號, 資料年月)，即使列完全相同也整份拒絕；不同市場的相同代號分別呼叫，互不影響。

## 月營收與原始字串

只正規化 `營業收入-當月營收`：以 ASCII 全匹配 `(?:0|-[1-9][0-9]*|[1-9][0-9]*)`，至多 64 位數（不含負號）。拒絕 `-0`、前導零、`+`、逗號、空白、小數、指數、全形數字。負數與零合法且保留。

輸出 `monthly_revenue_amount` 是**標準十進位字串**（與原字串相同，因為本身已是標準形式），不是 float，也不是 JSON 數字；例如 2^53+1 輸出 `"9007199254740993"`。其餘 13 個欄位（含百分比、上月、去年、累計、備註）都是不透明字串，維持原樣（包含空白、NUL、全形字元），不解讀、不轉換、不回填過去月份。

## 輸出結構

根物件鍵：`schema`（`revenue-observation-inspect/1`）、`command`（`inspect`）、`status`（`parsed`）、`profile`（`tw-monthly-revenue-json-observed/1`）、`proposed`（`true`）、`market`、`expected_period`、`input_sha256`、`body_bytes`、`summary`、`observations`、`claims`。

- `summary`：`rows`、`negative_monthly_revenue`、`zero_monthly_revenue`、`report_date_counts`（ISO 日期 → 正整數）。
- `observations`：依原輸入順序，`row_index` 從 0 起，不排序、不去重。每筆含 `market`、`source_file_sha256`、`row_index`、`company_code_raw`、`source_period_raw`、`source_period_month`、`report_date_raw`、`report_date_iso`、`monthly_revenue_amount`、`raw`（14 欄精確副本）。
- 角色欄位：`unit`、`currency`、`accounting_basis`、`published_at`、`revision_seq`、`issuer_id`、`first_seen_at` 皆為 `null`；`publication_verified`、`first_seen_verified`、`revision_history_complete`、`readiness` 皆為 `false`。
- `claims`：`source_authenticity_verified`、`historical_availability_verified`、`evidence_independently_verified`、`database_applied` 皆為 `false`。

### blockers（固定順序）

`unit_unconfirmed`、`currency_unconfirmed`、`accounting_basis_unconfirmed`、`issuer_id_unresolved`、`publication_time_unknown`、`revision_seq_not_provided_by_source`、`first_seen_unverified`、`period_semantics_not_source_verified`。

`period_semantics_not_source_verified` 表示：功能測試無法驗證官方對期間語意的定義。

## 這個工具不代表什麼

- `parsed` **不代表** temporal-ready；`profile`、`claims` 與逐列 `readiness:false` 才是準確描述。
- 單位、幣別、會計口徑目前**證據未確認**，並非「不可知」；需另行固定外部官方證據後才能採用，在此之前不預設任何值（含千元、TWD、合併／個體）。
- 出表日期不是公司公告時間，也不是 HTTP `Date`／`Last-Modified`；解析出的日曆日期不是可信的歷史公告時間。
- 一個月的觀測樣本不代表其他月份；不宣稱 PIT、完整歷史、來源真實性或可交易性。
- 不含下載器、資料庫、版本存放；僅本機階段。

## 容器

[Dockerfile](../../containers/revenue-json/Dockerfile)使用固定的官方基底 `python:3.11.16-slim-trixie@sha256:e41613d4…b41e`（完整摘要見檔案），僅 `COPY revenue_json.py /app/revenue_json.py`；不需要 wheel、pip 或 requirements。以 UID/GID 1000:1000 執行，`ENTRYPOINT ["python", "/app/revenue_json.py"]`、`CMD ["--help"]`。建置 context 只有 `Dockerfile` 與 `revenue_json.py` 兩個檔案，不含測試、資料或機密。

## 測試

`test_revenue_json.py` 使用合成資料，98項單元在Python3.11.16／3.13.13通過。執行 `python -m unittest test_revenue_json` 前，將[Dockerfile](../../containers/revenue-json/Dockerfile)複製到臨時測試目錄，與兩個Python檔並列（靜態建置契約測試會讀取它）。正式容器只有revenue_json.py；測試時另掛載測試檔及Dockerfile，不覆蓋正式程式。

初輪一項測試期望修正、獨立1990列／邊界案例與容器詳細紀錄見證據（本機紀錄）。
