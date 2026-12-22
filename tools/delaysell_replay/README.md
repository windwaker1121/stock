# delaysell 離線診斷重播

重播 `u25_stock_all_delaysell.ipynb` 第 29 格評分情境:使用凍結的 XGBoost 模型,不訓練、不讀 pickle、不執行交易。結果僅為**候選(candidate only)**,歷史精確價格與試驗次數未知。

環境:Python 3.7.17、pandas 0.24.2、numpy 1.19.5、xgboost 1.2.0。

## 使用

```python
import delaysell
diag = delaysell.run(dataset, opens, initial, pool, cols, model_path, out)
```

- `dataset`:MultiIndex (`stock_id` str, `date` Timestamp)、115 個特徵。
- `opens`:未還原日開盤價,遞增 DatetimeIndex、欄為股票代號,不前填。
- `initial`:1108 檔候選代號;`pool`:182 檔排序代號;`cols`:有序 89 個特徵。
- `model_path`:原生 XGBoost 1.2 JSON,執行前驗證 sha256 `fdc937cd…db7d2`,不符即中止;以 `cols` 指派特徵名稱,`cpu_predictor`、`nthread=1`。
- `out`:已存在的空目錄。輸入須由呼叫端事先驗證。

## 輸出

- `out/replay.csv`:date、ids(同分全取)、score、return(平均報酬 × 手續費與稅後係數)、multiple(累積)。
- `out/diagnostic.json`:各階段實際/預期筆數、分數(預期 3.0102115469887605)與差異、第 29 格訓練子集(缺漏代號、FutureWarning、float64 矩陣 SHA256)、第 34 格(首個評分日、可用欄位與預期 `KeyError`,不修復)、期數比對與最高分最大值。

## 需確認的假設

- `_ratio(x) = (exp(x)-exp(-x))/(exp(x)+exp(-x))`(float64,溢位時 inf/inf = NaN;不用 sigmoid 或 `np.tanh`),訓練與評分各只套用一次。
- 預期「nofil 54400×118」為特徵分位數過濾**之後**、完整樣本、2015(含)以前,筆數取自 `tr`(`actual.nofil_train`);未過濾版本另存為 `actual.nofil_train_unfiltered`(無預期值)。
- 各資料集的日期於 `.loc` 後自行計算(排除缺漏日期);`return`/`rank` 以 `df['return']=r.unstack()` 方式依索引指派,不 join、不重排。缺漏股票代號沿用舊版 `.loc` 行為。
- 第 34 格:取第一個評分日的實際評分列,`resultReg_fil0` 填入計算分數,讀取 `resultReg_all0`;`diagnostic.json` 的 `cell34` 記錄首日、可用欄位與 `KeyError`。無評分月份時拋出例外。
- 診斷含期數 58 比對(`periods_match`)與最高分最大值(`top_score_max`);JSON 不含 NaN(以 null 取代)。
- 測試使用 `unittest`。
- 訓練子集保留全部 115 個特徵加 `rank`、`return`、`stock_id`(對應 118 欄)。
- 本次未執行任何程式或測試。
