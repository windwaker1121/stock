# valuation_json — 估值 JSON 純離線解析器（提案實作）

> **狀態：已完成本機獨立驗收。** Python3.11.16與3.13.13各67單元、真實1990列／33成功92拒絕及固定映像入口通過。證據（本機紀錄）。所有規則仍為窄工程profile，不是官方全歷史承諾。

## 範圍

- 單檔 stdlib 純解析／CLI：`valuation_json.py`。不使用環境變數、時鐘、亂數、網路、DB、temporal validator，也不引用任何其他業務模組或營收 parser（未接營收 bundle，未修改任何封存模組）。
- 輸入為「已保存的單一 JSON body」，由呼叫端提供明確的 SHA-256、市場與預期日期。

## API

```python
parse_response(raw, expected_sha256, market, expected_date_iso) -> dict
inspect_file(path, expected_sha256, market, expected_date_iso) -> dict
main(argv=None) -> int
```

- `raw` 必須是 exact `bytes`；其餘參數必須是 exact `str`（不接受子類別）。
- `market` ∈ `twse` | `tpex`；`expected_sha256` 為 64 位小寫十六進位；`expected_date_iso` 為 ASCII `YYYY-MM-DD`，須為真實日曆日，年 0001..9999。
- `path` 非空、不含 NUL、`os.fsencode` 可編碼。所有參數先於讀檔驗證。
- `ParserFailure(stage, code)` 只帶固定標籤，不含輸入內容。已知失敗由 API 拋出；非預期例外與 `KeyboardInterrupt` 原樣傳遞。未知標籤、或 stage/code 不符固定對應表者，會被清洗為 `internal / unknown_failure_label`。

## 解析順序與整份拒絕

1. 參數驗證 → body 1..8388608 bytes → SHA-256 比對 → strict UTF-8、不得有 BOM → JSON。
2. JSON：**所有數字 token**（整數、小數、指數、巨大數）一律拒絕，不先轉 int/float；拒絕 `NaN`/`Infinity`、任何層級的重複 key、過深巢狀（在 JSON 或 schema 層拒絕，不假設特定層數）、無效 Unicode／孤立 surrogate。
3. 頂層為非空 array，列數 ≤ 20000；每列為 exact dict，keys 與市場集合**完全相等**，所有值皆為 exact `str`，每個字串 UTF-8 ≤ 16384 bytes。
4. 欄位規則通過後才輸出；任何一列違規即整份拒絕，無部分接受。

## 市場 profile

| 市場 | keys |
|---|---|
| TWSE | Date, Code, Name, ClosePrice, DividendYield, DividendYear, PEratio, PBratio, FiscalYearQuarter |
| TPEX | Date, SecuritiesCompanyCode, CompanyName, PriceEarningRatio, DividendPerShare, YieldRatio, PriceBookRatio |

- 公司碼：4 個 ASCII 數字，保留前導 0、不 trim、不過濾股票母體；同檔任何重複公司碼（即使內容相同）整份拒絕。
- 日期：TWSE 8 碼 `YYYYMMDD`（年 0001..9999）；TPEX 7 碼 `YYYMMDD`（民國 001..999，加 1911）。須為真實日曆日（含 2000 閏年、1900/2100 非閏），轉成的 ISO 必須等於 `expected_date_iso`，且每列日期相同。日期格式正確**不代表**公告時間或來源日期語意已驗證。
- Opaque 欄（TWSE `Name`/`DividendYear`/`FiscalYearQuarter`、TPEX `CompanyName`）：必須非空字串，不 trim（空白字串仍視為非空）、不解析期間內容，字面 `N/A`、`-` 不視為缺值。
- 所有 raw 欄位原樣保留於 `raw`。

## 測量欄與缺值

測量欄順序：TWSE `[ClosePrice, DividendYield, PEratio, PBratio]`；TPEX `[PriceEarningRatio, DividendPerShare, YieldRatio, PriceBookRatio]`。

- 缺值 allowlist（僅此，不擴大）：TWSE `ClosePrice`/`DividendYield`/`PEratio` 的空字串 `""`；TPEX `PriceEarningRatio` 的 `N/A`（不 trim、不 casefold）。
- 其他測量欄出現空字串、`N/A`、`-`、`--`、`NA`、`null`（非字串亦拒）一律整份拒絕。不為市場不存在的欄位創造缺值。
- 缺值原因未知，不推斷（例如不推論 EPS ≤ 0）；空字串與 `N/A` 不是 0；`0`／`0.00` 不是缺值。
- 數字 grammar（ASCII）：`-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?`，總位數 ≤ 64、小數位 ≤ 32。拒絕 `+`、指數、逗號、空白、前導零、`.1`、`1.`、非 ASCII，以及負零（`-0`、`-0.00` 等）。非零負值允許（工程 profile，並非樣本已觀測）；`0`、`0.00` 允許。
- 數值以**原字串**保存：不轉 int/float/Decimal、不去尾零、不做百分比換算、不重算 EPS／股利／PE／PB。

每筆 measurement：`{source_field, raw, value, status}`，`status` 為 `numeric`（`value` = 原字串）或 `source_missing`（`value` = null）。

## 輸出

成功 root keys：`schema`(`valuation-observation-inspect/1`)、`command`(`inspect`)、`status`(`parsed`)、`profile`、`proposed`(true)、`market`、`expected_date`、`input_sha256`、`body_bytes`、`summary`、`observations`、`claims`。

- `profile`：`twse-valuation-json-observed/1` 或 `tpex-valuation-json-observed/1`。
- `summary`：`rows`、`source_date_counts`、`measurements`（每欄 `numeric`、`source_missing`、`zero`、`negative`，且 `numeric + source_missing = rows`；`zero` 只計 numeric 且所有 digits 為 0；`negative` 只計 numeric 帶負號且非零）。
- 每筆 observation：`market, source_file_sha256, row_index(0-based), company_code_raw, source_date_raw, source_date_iso, measurements, raw`，另有 `issuer_id/published_at/first_seen_at/revision_seq/currency` 皆為 null；`readiness/publication_verified/first_seen_verified/revision_history_complete` 皆為 false；`blockers` 固定有序七項（issuer_id_unresolved、publication_time_unknown、first_seen_unverified、revision_seq_not_provided_by_source、currency_unconfirmed、source_date_semantics_not_verified、measurement_semantics_not_fully_verified）。
- `claims`：`source_authenticity_verified`、`historical_availability_verified`、`evidence_independently_verified`、`database_applied` 皆為 false。
- 結果為普通可變資料，不是 capability；每次呼叫回傳新物件。

## CLI

```
python valuation_json.py inspect --input PATH --expected-sha256 HEX --market twse|tpex --expected-date YYYY-MM-DD
python valuation_json.py --help
```

- 四個選項各必須出現一次；不接受 `=` 形式、縮寫、未知或重複選項。僅接受單獨的 `--help`（`args == ['--help']`）；`-h`、`inspect --help`、`inspect -h` 皆以 `invalid_arguments` 拒絕（exit 2，不讀 input 檔）。
- 成功：stdout 一行 canonical JSON（`ensure_ascii=True`、`allow_nan=False`、`sort_keys=True`、compact、結尾換行），exit 0。
- 失敗：stderr 一行 `{"schema":"valuation-observation-error/1","command":"inspect"|null,"status":"error","stage":...,"code":...}`，不含路徑、原始內容、公司、欄位或例外文字。
- Exit code：`0` 成功；`2` 引數或來源驗證失敗；`4` 非預期錯誤或輸出失敗；`130` KeyboardInterrupt。exit code 由固定分類決定，不信任可變的例外屬性。
- 非字串 argv 在辨識 command 前即拒絕，此時 `command` 為 null。help 輸出失敗亦輸出 error JSON（exit 4、`command` null）。
- **注意**：輸出失敗（exit 4）時，stdout 可能已寫入部分位元組；消費端不得把非 exit 0 的 stdout 當成有效結果。

## 檔案讀取

以 `O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC` 開啟，`fstat` 必須是 regular file（拒絕 symlink／FIFO／目錄），以 limit+1 有界讀取，FD 於 `finally` 關閉；每個 input 檔只讀一次，不做任何寫入。**不提供**對惡意祖先目錄（例如路徑中間元件被替換）的防護宣告。

## 未知與限制（非 PIT）

- 不主張：來源真實性、任意歷史可得性、獨立證據、DB 已套用、PIT／first-seen／修訂完整、公告時間、幣別、可交易性、全市場適用。
- `DividendYear`／`FiscalYearQuarter` 為 opaque，不可推導可用時間；TPEX `YieldRatio` 單位未驗證，TWSE 殖利率亦不做比例換算。
- Date 年制（TWSE 西元、TPEX 民國）為格式推論；其他長度一律拒絕，不猜測。
- 上限數值（8 MiB、20000 列、16 KiB、64/32 位）為工程提案，非官方規格。

## 測試與容器

`test_valuation_json.py`使用標準unittest合成資料。將兩個Python檔與[Dockerfile](../../containers/valuation-json/Dockerfile)放入同一臨時目錄後執行`python -m unittest test_valuation_json`；本次兩版本各67項通過，包含容器靜態契約，沒有跳過。

[固定容器](../../containers/valuation-json/README.md)只有正式parser，Python3.11.16、UID1000、兩檔建置context、無第三方套件。實際映像入口與真實1990列已驗收。初輪一個測試期望及CLI多餘help別名的修正紀錄見證據（本機紀錄）。
