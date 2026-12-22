# 股票研究前處理消融工具（離線）

`variants.py` 以**同一份來源 Parquet、同一個已驗證模型、同一組特徵與 iteration range**，
重建四種寫死的前處理變體並比較預測差異。本工具只做診斷性比較：
**不評估獲利能力、交易價值或模型訓練是否正確；模型訓練來源（provenance）未知。**
這是固定版本實驗，不是舊版與新版的比較。

不需要網路、Git，也不會反序列化任何 pickle。執行時 `PYTHONPATH` 上須有既有的 `replay.py`
（本工具只呼叫它，不修改它）。

## 用法

```bash
python3 variants.py \
  --source feature_cache.parquet \
  --package package.json --expected-package-sha256 <hex> \
  --reference replay_report.json --expected-reference-sha256 <hex> \
  --model model.json \
  --output /path/to/NEW_DIR
```

結束碼：`0` 成功；`2` fail-closed（stderr 會印出 `FAILED ...`）；其他未預期錯誤會直接拋出 traceback，
這種情況下也不會輸出任何 `successful` 結果。

## 驗證順序（全部 fail-closed）

1. `--output` 已存在（包含舊的不完整目錄）就拒絕執行。
2. package：讀一次 bytes，**先比對 SHA-256 再解析**；JSON 解析很嚴格（拒絕 NaN/Infinity、溢位數字、重複鍵）。
   沿用 `replay.validate_package` 檢查 schema 1 與 `baseline_mode == "legacy_compatibility"`；全部欄位位於頂層：49 個有序 `feature_names`、89 個 `gate_features`、`shape == [len(row_keys), 49]`、
   `matrix_dtype == "<f8"`、`nan_policy == "allow"`、`row_keys` 合法、唯一且已依 (date, stock_id) 排序，
   以及 `artifacts.feature_cache_parquet`、`artifacts.active_model` 的 SHA-256。
3. reference：同樣先驗證 hash 再解析。沿用 `replay.validate_report`，必須是 `schema == "real-model-replay/1"`、`status == "ok"`、`mode == "pickle"`；
   四個 hash 都要對上：`package` = package 檔 hash、`matrix` = package `matrix_sha256`、
   `source_pickle` = `artifacts.active_model`、`exported_json` = 模型 JSON 的期望 hash。
   `feature_names`/`row_keys`/`shape` 必須與 package 相同；predictions 必須是有限且可精確表示為 float32 的值，
   且與 `predictions_sha256` 一致；`execution.iteration_range == [0,166]`；`checks.repeat/booster/json_roundtrip` 都為 true。
4. 模型 JSON：**載入前**先用 reference 的 `exported_json` 驗證 hash。
5. 來源 Parquet：用 package 的 `artifacts.feature_cache_parquet` 驗證 hash，再從同一份記憶體 bytes 解析（避免 TOCTOU）。
   index 必須是 MultiIndex `['stock_id','date']`、stock_id 為非空字串、date 是不帶時區、午夜整點的時間戳、
   列與欄都不可重複，必要欄位必須存在，所有資料欄位均為 float64。
6. 重建 baseline（`legacy_gate89`），row_keys、shape、matrix SHA-256 必須與 package/reference **完全一致**。
7. 用全新的 `xgboost.XGBRegressor()` 以 `load_model(bytearray(已驗證 bytes))` 載入模型，
   要求 `num_boosted_rounds() == 166`，再呼叫 `replay.prepare(model, pkg, xgb)`（有序特徵名稱、CPU 單執行緒），並核對其回傳的 `iteration_range == [0,166]`。
8. 以 `replay.predict_checks(model, df, (0,166), np, xgb)` 預測（內含 repeat-wrapper 與 Booster/DMatrix 一致性檢查）；
   baseline 的 `<f4` 預測 bytes 必須與 reference **逐位元相同**。
9. 檢查各變體的要求（見下表），全部通過後才產生報告；所有 JSON 在建立輸出目錄**之前**就已序列化完成。

## 四個變體（寫死，不組合、不改模型/特徵/版本/iteration range）

| 名稱 | gate（transform 前 dropna） | 轉換 | 要求 |
|---|---|---|---|
| `legacy_gate89` | 89 個 gate 欄位 | `(exp(x)-exp(-x))/(exp(x)+exp(-x))`，保留產生的 NaN | 必須重現 package 與 reference |
| `tanh_gate89` | 89 個 gate 欄位 | `np.tanh(x)`，不填值 | row keys 與 baseline 相同 |
| `fill_gate89` | 89 個 gate 欄位 | legacy 轉換後 NaN→`-1.1` | keys 相同；只取代 baseline 的 NaN，有限值逐位元不變 |
| `legacy_gate49` | 只用 49 個模型特徵 | legacy 轉換 | 包含所有 baseline keys；共同列的矩陣 bytes 與預測完全相同 |

流程：`dropna(gate 欄位)` → 依 (date, stock_id) 排序 → 依 package 順序選出 49 個模型特徵 → 非線性轉換。
原始資料中刻意存在的 Inf 會經過轉換（legacy 轉成 NaN、tanh 轉成 ±1），**絕不直接送進模型**；
若矩陣中仍有 Inf 則拒絕。NumPy 的 overflow/invalid 警告只在 legacy 轉換內被抑制。
所有矩陣均為 little-endian float64、C-contiguous，允許 NaN。

## 輸出（新目錄）

```
NEW_DIR/
  <variant>/matrix.bin    # 原始 <f8 C-order bytes，shape 見 report
  <variant>/report.json   # status、variant_config、輸入/模型/package/reference hash、features、
                          # row_keys、shape、matrix/prediction SHA-256、float32 預測清單、
                          # repeat/booster 檢查、NaN 總數與各特徵 NaN 數、runtime 版本、執行控制
  summary.json            # 最後才寫入，可視為完成標記
```

JSON 一律用 `allow_nan=False`。檔案以 `xb` 模式建立，不會覆寫。若寫檔途中失敗（例如磁碟滿），
目錄可能不完整且**沒有 `summary.json`**，請手動刪除後換一個新路徑重跑。

## summary.json 比較語意

- 只有 identity 完全相同才允許比較：`inputs`、`model`、`reference`、`feature_names`、`execution`、`runtime`；
  `variant_config` 的差異會在 `config_differences_vs_baseline` 中明確列出。
- 以驗證過的唯一 `(date, stock_id)` key 對齊，**絕不按位置對齊**；新增/移除的列另外列出，**不會被當成 0**。
- 每個日期：覆蓋率（baseline/variant/共同數量、新增/移除的 keys）；共同 universe 中數值不同與 float32 位元不同的數量、
  最大絕對差、RMSE；排名變動的數量與最大名次位移；共同 universe 與完整 universe 的選股差異；
  被選中的新增列；第二名與第三名的分差（不足 3 檔時為 null）；`change_kind`（`none`/`coverage_only`/`score_only`/`coverage_and_score`），
  用來區分「只是覆蓋率改變」與「分數改變」。
- 排名：分數由高到低，同分時 stock_id 遞增（Python 字串順序）。
- 選股：分數 `>=` 第二高分數（以排序後第二個值為準），**所有同分都納入**（不固定只取 2 檔）；每個日期至少要有 2 檔，否則失敗。
- 彙總：排名、共同選股、完整選股、覆蓋率、分數各自有變動的日期數與月份數（以 `YYYY-MM` 計）。
- 矩陣診斷（只看共同 keys）：both-NaN、NaN→有限值、有限值→NaN、有限值位元差異（另計 ±0 的差異）、
  最大有限值絕對差（排除 NaN 配對），以及各特徵的變動格數與 NaN→有限值格數。不接受 Inf。

## 與既有重播工具的介面

Codex 已核對實際 `replay.py` 與前一階段報告，修正 Claude 初稿的介面假設：

- package 使用既有 schema 1，欄位在頂層，artifact hash 是字串；模型特徵必須包含於 gate 欄位。
- reference 使用既有 `real-model-replay/1` 的 `status: ok`；變體工具自己的報告另用 `status: successful`，兩者不可混用。
- 沿用既有 package／report 驗證器，額外固定 49／89 欄、166 輪及 `[0,166]` 推論範圍。
- `prepare` 回傳 `(info, execution)`，`predict_checks` 回傳已驗證的 `<f4` bytes。
- 不修改既有版本比較器；此工具用獨立的變體契約與按鍵值對齊的比較。
- 若其他平台無法重建相同矩陣或分數，會停止，不能自行放寬成成功。

## 測試

```bash
PYTHONPATH=../model_replay python3 -m unittest -v test_variants.py
```

`test_variants.py` 有 26 個只用合成資料的單元測試（需要 NumPy/pandas 與既有 replay.py；不載入真實模型），
涵蓋：key 重新排序 vs 依位置對齊、新增候選股只改變完整選股、超過 2 檔同分、每日不足 2 檔、
重複/無效 keys、模型/來源/特徵 identity 不符、非有限分數、NaN→有限值與 both-NaN 計數、±0 位元差異、
Inf 拒絕、baseline 不符時 fail-closed、拒絕覆寫、hash 先於解析、嚴格 JSON、各轉換/gate 只影響預期的部分，
以及 package/reference 契約、既有成功狀態名稱與推論範圍驗證。26 項已在固定新容器通過；實際資料結果見 驗收報告（本機紀錄）。
