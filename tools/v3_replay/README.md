# rich_tanh_v3.py -d 10 --test（PRIMARY）離線重播（候選快照）

由已驗證的 v315 重播就地改寫。本機離線重建，**僅供離線研究，尚未驗證為原始基準或 point-in-time 結果**。

## 用法

```
python replay_v3.py DIR OUT     # OUT 必須不存在，不覆寫
python -m unittest test_v3      # 單元測試
```

環境（兩組皆支援）：Python 3.7 + numpy 1.19 + pandas 0.24 + xgboost 1.6.0（CPU predictor，`cpu_predictor`）；Python 3.11 + numpy 1.26 + pandas 2.2 + xgboost 2.1.4（`device=cpu`）。載入前先驗證 `model.json` 原始 sha256（`e6991996…78373`，即 `Reg_fil_1_1_xgbs.pickle[0]`）；目標函數須為 `reg:squarederror`、共 166 棵樹，模型欄名與順序須與下列 49 欄完全相同，**沒有無欄名的補救路徑**，不符一律拒絕。rank 模型停用。不做下載、網路、SQL、pickle、訓練，也不 import matplotlib（圖表由審閱者另外繪製）。

## DIR 輸入（由呼叫端準備並驗證雜湊）

`context.json`、`feature_keys.json`、`feature_names.json`、`features.f64.bin`、`columns.json`（89 欄 `TO_CF`）、`model.json`、`prices.csv`。

## 重現規則

- 閘門：任一 89 欄 `TO_CF` 為 NaN 的列剔除（dropna）；以原始 exp 比值（float64）計算 tanh，溢位產生的 NaN 保留為缺值（該列不剔除）。
- 之後才依序取 49 個模型特徵（皆屬 `TO_CF`）建立 DMatrix（`missing=nan`、`nthread=1`）：
  `sma240, pe, acc240, acc60, acc120, rsv240, acc20, pn, HT_DCPERIOD, acc5, BETA, ADOSC, CMO, SIN, mom8, mom10, acc10, ULTOSC, bias5, STDDEV, MACDEXTmacdsignal, MACDFIXmacdsignal, MACDmacdsignal, bias60, MACDEXTmacdhist, MACDFIXmacdhist, MACDmacdhist, bias120, rsv60, TRANGE, rsv120, ROCP, CCI, mom7, mom9, mom4, MOM, mom6, ROCR, ROC, WILLR, bias20, mom5, mom1, bias10, ATR, mom2, mom3, rsv20`
- 標籤：未 bfill 的開盤價先 `shift(-1)`，再以 bfill reindex 到全部樣本日，取下一樣本日比值（不位移）。
- 無價格列的宇宙股票以全 NaN 欄表示（0050 必須存在；曾有合格列者拒絕，否則保留於 coverage）。
- 最後訊號日可能晚於最後交易日：其前一期標籤合法為 NaN（不補值）；若下一樣本日仍有後續開盤價卻缺標籤則拒絕。結尾被鎖定的交易予以保留，舊版繪圖截斷之日期於 summary 的 `loop_dates_after_last_trading`、`clamped_buys`、`curve_dates` 分別回報。
- 選股（`result4_1_10`）：分數 ≥ 第二大值（含所有同分），保持原股票順序。
- 交易錨點：**訊號日 + 1 個日曆日**，賣出與買進皆由此錨點計算。賣在「訊號日當天或之前」最後一個交易日的收盤；買在「訊號日之後」第一個交易日的開盤（超過最後交易日則鎖定最後一日）。訊號日本身、標籤、曲線日期皆不位移；費用、取整、resume、日誌、輸出與舊版相同。例：週五訊號 → 週五收盤賣、下週一開盤買；週六／週日訊號亦同。
- 最後 resume 以最後一次買進開盤價計值；myrs 末筆截斷；0050 至 2025-06-17（含）除以 4。
- 日曆不合理、缺價格、keys 不符、分數非有限值時直接拒絕（exit 1），不產生部分結果。

## 輸出

`scores.csv`、`coverage.csv`、`ledger.csv`、`periods.csv`、`curves.csv`、`summary.json`。

## 固定區間重跑（`window_v3.py`，GC 89 欄模型）

```
cd tools/v3_replay
python window_v3.py INPUT OUT --warmup-start 2023-12-15 --backtest-start 2025-12-10 --backtest-end 2026-12-15 --as-of 2026-12-22
python -m unittest test_window_v3 test_v3
```

`full_features.py` 由同層 `../full_features/` 自動載入；放在其他位置時以 `PYTHONPATH=/path/to/full_features` 指定。需 Python 3.11、pandas 2.2.3、numpy 1.26.4、TA-Lib、xgboost 2.1.4。

- INPUT 平放：`prices.csv`、`revenues.csv`、`context.json`、`catalog.json`（`features`）、`columns.json`、`model.json`、`manifest.json`。`prices.csv`/`revenues.csv` 須符合 manifest 的 `files.*.sha256`；`columns.json` 原始 sha256 須為 `dff252ec…a1a1` 且等於 89 欄 `TO_CF`；`model.json` 原始 sha256 須為 `a8ff94c4…46a4c`（87 棵樹、`reg:squarederror`）。模型檔不改寫；有欄名時須與 `TO_CF` 完全一致，僅此 hash 的無欄名 JSON 於記憶體依已核對欄序補名；舊 49 欄路徑（`replay_v3.py DIR OUT`）維持原嚴格檢查、無補名。不讀 pickle、DB、網路。
- 日期一律 `YYYY-MM-DD`，須 `warmup-start < backtest-start <= backtest-end <= as-of`；`as-of` 預設今天，只驗證並記錄於 `run.json`，不影響任何結果。
- 原始行情、營收先裁切至 `[warmup-start, backtest-end]` 才計算；`context.start_date` 以暖機起日取代，訊號為回測區間內（含首尾）每月 10 日，與來源 `sample_dates` 無關；只接受 `revenue_shift=false`、`month_offset_days=0`。
- 拒絕條件（exit 1，不留 OUT 與暫存）：雜湊不符；`backtest-end` 非 0050 交易日（資料不足時不會悄悄截短）；最後訊號之後區間內無開盤價（不回壓到最後一日）；首期暖機天數（含當日）< 481（acc240 暖機；以裁切後行情的「所有股票日期聯集」計算，即 `full_features` 實際使用的日曆，0050 自身無行情日不影響，`run.json` 記錄 `warmup.calendar='market_union'`）；`prices.csv` 原始最早行情日晚於 `warmup-start`（快照不涵蓋所要求的暖機起點，不會悄悄縮短；僅檢查行情）；任一期無營收標記或無合格列；TA 錯誤；OUT 已存在。
- 只有正式期訊號進入預測、選股、交易與帳務，從全新 500000 開始；訊號翌日成交、末期未知標籤、費率、累乘與 `replay_v3` 相同。
- OUT：`scores.csv`、`coverage.csv`、`ledger.csv`、`periods.csv`、`curves.csv`、`summary.json`、`features.f64.bin`、`feature_names.json`、`feature_keys.json`、`context.json`（正式）、`run.json`（日期、暖機筆數、模型、輸入與工具 SHA256）。

## 狀態

已於兩個斷網容器各通過 23 項測試。參閱逐筆驗算與日期限制（本機紀錄）。
