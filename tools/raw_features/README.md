# 首批價格特徵重建工具（候選版，PIT 未驗證）

> **已驗收26項合成測試**：Python 3.11.16、NumPy 1.26.4、pandas 2.2.3。Codex 已修正兩個測試的 pandas 行為假設，補上 request 日期範圍檢查及報告版本紀錄；實際快照驗收記錄見本批證據（本機紀錄）。

## 用途與範圍

本工具從原始行情 CSV 的 `close` 欄重建 18 個候選價格特徵，最後輸出 sampled 小矩陣。

它**不是**完整策略，也**不**證明 point-in-time（PIT）或舊 cache 的來源。它不會載入模型或原始策略程式，也不做當日合成、live 行情、月頻 gate 或 exp-ratio。

`report.json` 一律寫 `status = rebuilt_candidate_pit_unverified`，兩個 claims 都是 `false`。

## 使用方式

```
python rebuild.py --prices price.csv --prices-sha256 HEX \
  --request request.json --request-sha256 HEX --output NEW_DIR [--require-pit]
```

依賴：Python 3.11、NumPy 1.26、pandas 2.2，其餘只用標準函式庫。

在儲存庫根目錄執行：`python -m unittest discover -s tools/raw_features -p 'test_*.py' -v`。

### 結束碼

| 碼 | 意義 |
|---|---|
| 0 | 成功，stdout 印一行精簡 JSON 摘要 |
| 2 | 參數錯、hash 不符、輸入不合法、`--require-pit`、輸出目錄已存在 |
| 1 | 運算失敗（切片或 `reindex` 失敗）、寫檔失敗、非預期例外 |

失敗時 stdout 為空，stderr 印 `{"error","detail"}` JSON，不回顯檔案內容。

### 處理順序

1. **PIT 檢查**：`--require-pit` 一律失敗，而且在讀任何檔案之前就失敗，因為本工具從不驗證 PIT。
2. **參數與路徑**：檢查 hash 格式，以及輸出路徑必須不存在、父目錄必須存在。
3. **開啟輸入**：用 `lstat` 加 `O_NOFOLLOW|O_NONBLOCK` 開檔，要求是 regular 檔案、不是 symlink，並比對 inode。
4. **驗 hash**：先驗 request 的 sha256，再驗 prices 的 sha256（prices 這一步會同時做位元組層級的結構計數）。
5. **解析**：兩個 hash 都相符後才開始 parse。
6. **運算**：全部在記憶體完成。
7. **寫檔**：最後才 `os.mkdir` 建立輸出目錄並寫入 4 檔。寫檔失敗時只刪除這次新建的目錄。

## 純函式介面

- `parse_request(bytes) -> dict`
- `hash_and_scan(fh) -> (sha256, CsvScan)`，接著 `parse_prices(fh, scan) -> Prices`
- `validate_prices(df) -> Prices`
- `build_close_frame(prices, start_date, selected_stocks, mode) -> (frame, diagnostics)`
- `compute_feature(close_frame, name)`
- `sample_features(close_frame, sample_dates) -> (matrix, row_keys, counts)`
- `render_outputs(...)` 產生 4 檔的 bytes；`write_outputs(dir, files)` 負責寫入

## 數值契約重點

1. **篩選**：取 snapshot 中所有股票 `date >= start_date` 的列，不是只取 selected_stocks，因為非 selected 股票的日期也會進入 index 聯集。每檔股票建一個 Series，沒有剩餘資料的股票保留為空 Series。接著執行 `pd.DataFrame(data=dict_of_series)`。
2. **`candidate_legacy`**：不排序，直接 `.ffill()`，再 `[start_date:]`，再選 selected_stocks。
   - index 方向由 pandas 決定：只要有兩個以上不相等的 index 做聯集，通常會變成升冪；只有一個非空 index 時則保留降冪。
   - 降冪時，ffill 可以由較晚日期往較早日期填值；字串 `[start_date:]` 切片另受 pandas 版本影響。在已執行案例中，0.24.2只保留起始日，2.2.3保留完整降冪範圍。本工具以2.2.3驗收，不能將 `candidate_legacy` 解讀為所有情況都與0.24.2相容。
   - 這些都只記錄在 report 的 `close_frame.*.index_direction`，工具不宣稱它就是舊 cache 的行為。
3. **`ascending`**：建構後、ffill 前先 `sort_index(ascending=True)`。這是明訂排序的候選；原 DataFrame 聯集本來就升冪時，數值可能相同。
4. **特徵公式**：照規格的運算順序實作，不轉 float32，不填首列缺值。NaN 和 inf 依 pandas 語意處理，constant rsv 維持 NaN。
5. **取樣**：每個特徵各自 `reindex(pd.DatetimeIndex(sample_dates), method="ffill")`，只保留 sampled 小矩陣，不事先排序。index 非單調時 pandas 會拋錯，工具以 exit 1 明確失敗。

## 輸出（4 檔）

- `features.f64.bin`：little-endian float64，C-order，shape 為 `(len(sample_dates)*len(selected_stocks), 18)`。外層是 sample_dates 升冪，內層是 selected_stocks 的給定順序。
- `row_keys.json`：`[[date, stock_id], ...]`，順序與矩陣列相同。
- `feature_names.json`：18 個特徵名稱，依固定順序。
- `report.json`：`sort_keys`、indent 2、結尾換行，不含時間戳或絕對路徑，也不含自身的 hash。內容包括：
  - request 全文與兩個輸入 hash
  - Python／NumPy／pandas 版本及候選來源限制
  - snapshot 的列數、股票數，以及各數值欄的 nan/±inf 統計
  - 篩選後列數，以及各階段（建構、排序、ffill、切片、選欄）的 index 方向、列數、日期端點和缺值統計
  - 每個特徵 sampled 後的 finite/nan/posinf/neginf 計數
  - 其餘 3 檔的 sha256

## 已知限制與刻意選擇

- **NULL 與 NaN 合併統計**：`\N` 和 `NaN` 都讀成 NaN，統計裡合併計算，沒有分開記錄 NULL 數量。
- **數值解析比規格寬鬆**：為了正確捨入，使用 `float_precision="round_trip"`。它可能也接受大小寫不同的 `nan`、`inf`，以及結尾空白，比規格寬鬆。純文字垃圾值、底線數字（如 `1_0`）和空字串都會被拒絕。
- **欄位結構採固定匯出格式**：先檢查整檔行數／逗號總數、空欄位及 `""`，再由 CSV parser 與列數核對確認結構。不支援含逗號的引號欄位或空白行。
- **open 缺值整檔拒絕**：open 為 `\N` 或 NaN 時，視為整個檔案不合法並拒絕，不是只略過該列。
- **hash 與解析之間有微小時間窗**：hash 和解析使用同一個 fd，但檔案若在兩者之間被改寫，仍無法偵測。路徑中的父目錄 symlink 也不檢查。
- **記憶體**：CSV 一次讀進記憶體，`stock_id` 和 `date` 用 category dtype 以省記憶體；收盤價會另外複製一份。實際8,688,120列已在8 GiB限制容器內通過，尖峰用量未另外量測。
