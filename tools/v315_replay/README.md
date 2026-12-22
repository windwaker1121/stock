# v315 舊版月度回測重播（候選快照）

本機離線重建，**僅供離線研究，尚未驗證為原始基準或 point-in-time 結果**。

## 用法

```
python replay_v315.py DIR OUT     # OUT 必須不存在，不覆寫
python -m unittest test_v315      # 單元測試
```

環境（兩組皆支援）：Python 3.7.17 + numpy 1.19.5 + pandas 0.24.2 + xgboost 1.2.0；Python 3.11 + pandas 2.2.3 + xgboost 2.1.4。載入前先驗證 `model.json` 原始 sha256（`fdc937cd…db7d2`）；xgboost 1.2 匯出的 JSON 無欄名，以 `TO_CF` 補回，名稱不符一律拒絕。不做下載、網路、SQL、pickle、訓練，也不 import matplotlib（圖表由審閱者另外繪製）。

## DIR 輸入（由呼叫端準備並驗證雜湊）

`context.json`、`feature_keys.json`、`feature_names.json`、`features.f64.bin`、`columns.json`（89 欄）、`model.json`（reg_rank_xgbs_v2.pickle[1]，98 輪）、`prices.csv`。

## 重現規則（依 excerpt.txt）

- 任一 89 欄為 NaN 的列剔除；以原始 exp 比值計算 tanh（溢位產生的 NaN 保留為缺值）；Booster/DMatrix 單執行緒預測。
- 標籤：未 bfill 的開盤價先 `shift(-1)`，再以 bfill reindex 到全部樣本日，取下一樣本日比值。
- 無價格列的宇宙股票以全 NaN 欄表示（0050 必須存在；曾有合格列者拒絕，否則保留於 coverage）。
- 最後訊號日可能晚於最後交易日：其前一期標籤合法為 NaN（不補值）；若下一樣本日仍有後續開盤價卻缺標籤則拒絕。結尾被鎖定的交易予以保留，舊版繪圖截斷之日期於 summary 的 `loop_dates_after_last_trading`、`clamped_buys`、`curve_dates` 分別回報。
- 選股：分數 ≥ 第二大值（含同分），保持原股票順序。
- 賣在前一個交易日收盤，買在下一個交易日開盤（超過最後交易日則鎖定最後一日）；費用與數量取整順序與原碼相同。
- 最後 resume 以最後一次買進開盤價計值；myrs 末筆截斷；0050 至 2025-06-17（含）除以 4。
- 日曆不合理、缺價格、keys 不符、分數非有限值時直接拒絕（exit 1），不產生部分結果。

## 輸出

`scores.csv`、`coverage.csv`、`ledger.csv`、`periods.csv`、`curves.csv`、`summary.json`。
