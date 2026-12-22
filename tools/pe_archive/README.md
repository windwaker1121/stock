# PE 封存檔離線稽核

只用 Python 3.11 標準函式庫，唯讀分析，不連網、不連資料庫、不寫入正式資料。目的：僅產出「有證據」的 PE 回填候選，不做任何推估或補值。

## 用法

```
python pe_archive.py ARCHIVE_CSV PRICES_CSV UNIVERSE_CSV OUT
python -m unittest test_pe_archive
```

- `ARCHIVE_CSV`：無表頭，欄位 `date,done,twse,tpex`（2023-12-15..2026-09-04）。`f` 只計數並忽略；日期重複、格式錯誤或超出範圍即失敗。
- `PRICES_CSV`：有表頭（`stock_id,date,open,close,high,low,volume,pe,pn,dy`），逐列串流讀取，只處理母體內且在日期範圍內的列。空值為 `\N`、`NaN`。
- `UNIVERSE_CSV`：單行 4 位數代號（保留前導零）。
- `OUT`：必須是不存在的新目錄；執行失敗會清除已寫出的檔案。

## 安全解析

`t` 的兩份內容為 base64 後的 pickle 字串，**絕不呼叫 `pickle.load(s)`**。以 `pickletools.genops` 檢查，只允許單一字串（`BINUNICODE`/`SHORT_BINUNICODE`/`BINUNICODE8`）加 `PROTO/FRAME/MEMOIZE/BINPUT/LONG_BINPUT/STOP`；多餘位元組或其他 opcode 一律拒絕。內文民國年日期（西元 − 1911）須與該列日期相符，否則只丟棄該份回應並記入 `summary.json` 的 `rejected_responses`。

## 判定規則

- 來源 PE 為正數才是數值；空白、`-`、`--`、`N/A`、`NaN`、非正數視為「來源無資料」（保留標記，不補）。其他非數字字串列為「非數值」，計數但不補。
- 同日同代號來源值互相矛盾（重複列或兩市場）→ `conflict`，不補。
- 同日 join，不做前後補值。

## 輸出

- `candidates.csv`：`stock_id,date,old_pe,source_pe,market`，僅限資料庫 PE 缺值且來源當日為有效正數。
- `mismatches.csv`：資料庫為數值但與來源不同（差距至少 0.005 + 1e-9），不覆寫。
- `summary.json`：筆數與 `coverage`：`candidate`、`match`、`mismatch`、`db_nonnumeric_preserved`、`source_marker`、`source_nonnumeric`、`conflict`、`no_source`（價格列各只歸一類），另有 `no_trading_row`（來源有值但價格表無該列）。

資料庫既有數值與非數值標記一律保留，不會被覆寫。
