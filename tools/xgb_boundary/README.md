# tree_trace：固定 XGBoost JSON 樹邊界診斷器

> **本機驗收完成。** 18 項合成測試通過、0 skip；固定 JSON 模型的 2,008,268 個葉節點與官方 Booster 完全一致，舊／新／重跑報告逐位元相同。另完成 36 列獨立純量覆核及 24 組預先定義的反事實實驗，詳見驗收證據（本機紀錄）。

## 定位與範圍

- 純 NumPy／stdlib 診斷器：走訪已匯出（`json.load` 後）的 gbtree JSON dict，回報每棵樹的 leaf node ID，並統計實際走訪路徑上最靠近分裂門檻的樣本。
- **不**訓練、**不**載入 pickle、**不** import XGBoost、無檔案 I/O／CLI／網路。
- **不**取代官方推論或訓練；**不**模擬收益，也不代表任何可交易性。
- 只支援：`objective.name == "reg:squarederror"`、`gradient_booster.name == "gbtree"`、`num_class == "0"`、`num_target == "1"`、`num_parallel_tree == "1"`、`num_deleted == "0"`、`size_leaf_vector == "0"`（gbtree model 與每棵樹）、所有 `split_type == 0`、`categories*` 若存在必須為空、`tree_info` 若存在必須全為 0。其餘一律 `ValueError`。

## API

```python
from tree_trace import trace
leaves, report = trace(model, matrix, max_examples=16)
```

- `model`：XGBoost JSON 的頂層 dict（含 `"learner"`）。不會被修改。
- `matrix`：2D、native byte order 的 `float32` 或 `float64` `numpy.ndarray`，欄數須等於 `num_feature`；允許零列。不會被修改（內部另建 float32 副本）。
- `max_examples`：`int`，0..100；超出或型別錯誤（含 bool）為 `ValueError`。
- `leaves`：`int32`，shape `(nrows, ntrees)`。**每格是該棵樹 JSON array 中的原始 node index**（與 XGBoost `pred_leaf` 相同語意），不是「第幾個葉」。
- `report`：可 `json.dumps(report, allow_nan=False)` 的 dict，主要欄位：
  - `schema`、`nrows`、`nfeatures`、`ntrees`、`matrix_dtype`
  - `total_decisions`（所有 row×tree 經過的內部節點決策數）＝ `finite_decisions` ＋ `missing_decisions`
  - `features[j]`：`finite_left`、`finite_right`、`missing_default_left`、`missing_default_right`、`no_finite_opposite`、`one_ulp_crossing`、`min_distance`（無有限事件時為 `null`）
  - `no_finite_opposite_count`、`one_ulp_crossing_count`
  - `nearest`：依 `(distance, row, tree, node)` 升冪的前 `max_examples` 筆，每筆含 `row`、`tree`、`node`、`feature`、`value`（float32 值）、`threshold`、`branch`（`left`/`right`）、`opposite_float32_value`、`distance`
  - `notes`：counterfactual 範圍與非等價聲明

## 結構驗證

- learner／gbtree／tree 參數中的整數必須是十進位非負整數**字串**（如 `"157"`）；拒絕負號、`+`、小數、空白、全形數字、bool 與非字串。
- `num_trees` 等於 `trees` 長度；tree `id` 為連續 int（0,1,2,…）；tree `num_feature` 等於 learner 的值；`num_nodes >= 1`。
- `left_children`、`right_children`、`default_left`、`split_indices`、`split_type`、`split_conditions` 必須是 `list` 且長度為 `num_nodes`。前五者元素必須是 `int`（拒絕 bool／float／字串）；`split_conditions` 元素必須是 int 或 float，且轉 float32 後有限。
- `default_left` 只接受 int 0/1（bool 一律拒絕）。
- 葉：左右 child 皆為 `-1`；其 `split_conditions` 是葉值，保留但不累加。內部節點：兩個不同、範圍內、非 root 的 child，`split_indices` 在 `0..num_feature-1`。
- 圖結構：root 為 0；每個非 root node 恰有一個 parent（拒絕 shared child、self loop）；所有 node 可由 root 到達（拒絕孤立 node 與不含 root 的 cycle）。單一葉的 root stump 合法。
- `base_weights`、`parents`、`loss_changes`、`sum_hessian`、`base_score` 等不影響走訪的 metadata 不檢查、不重算。

## 數值與 missing 契約

依上游 v2.1.4 `predict_fn.h` `GetDecision` 與 `FVec`/`SplitCond` 為 float 的語意：

1. 矩陣先轉 float32（float64 → float32 為 round-to-nearest）。原矩陣含 ±Inf，或 float64 轉換後溢位為 Inf，皆 `ValueError`。NaN 允許；不同 NaN payload（含負號、signaling NaN）一律視為 missing，決策相同。
2. 門檻轉 float32。決策為 `value < threshold` 走左，**相等走右**；`-0.0 == +0.0`，故兩者對 0 門檻都走右。
3. NaN 走 `default_left` 指向的 child（1 → 左、0 → 右）。
4. 距離（只對有限值）：
   - 原本 `x < threshold`（左）：最近對側 float32 值為 `threshold` 本身。
   - 原本 `x >= threshold`（右）：最近對側 float32 值為 `np.nextafter(threshold, -inf, dtype=float32)`。
   - `distance = |opposite - x|`，以 float64 計算避免溢位；因此 distance 恆 > 0，等值不是零改動翻轉。
   - 若對側只能是 `-inf`（門檻為最小有限 float32 且走右），計入 `no_finite_opposite`，不產生距離、不輸出 Inf。
5. `one_ulp_crossing`：把 float32 值朝對側 `nextafter` 一格，若分支改變則計數；若那一格變成 Inf 則不計。
6. 已知注意點：JSON 十進位門檻由 Python 先解析為 float64 再轉 float32；XGBoost 匯出的 float32 最短表示法在此路徑下應還原為同一 float32，本輪已確認所有節點的 split_conditions 在官方重新匯出後 float32 bits 相同，固定輸入的 leaf IDs 也符合官方；任意其他 JSON 仍須另行覆核。

## 效能設計

逐樹、逐層對「仍在走訪的 row 索引」做 NumPy 向量化（每層一次 fancy indexing＋`np.where`），不為每筆每節點建立 Python 物件。統計使用 `bincount`／`np.minimum.at`；最近例只保留有界 top-K（每批先以目前第 K 名及 `np.partition` 剪枝、保留 tie，再以 `np.lexsort` 依 `(distance,row,tree,node)` 合併），不儲存全部走訪事件。

## Counterfactual 範圍

`opposite_float32_value` 與 `distance` 只描述**模型輸入空間**中的最小改動；不保證該值能由真實行情或特徵工程流程產生，也不證明對未來資料、其他 CPU／GPU、其他 XGBoost 版本或重訓模型等價。

## 測試（已執行）

`python -m unittest test_tree_trace`（本次使用 NumPy 1.26.4／Python 3.11.16，18 項全部通過）。內容：

- 合成完整 learner/gbtree dict fixture；獨立的逐列 Python scalar walker 與暴力事件收集，對照 leaves、各 feature 計數、`min_distance` 與 top-K。
- 手算例：嚴格 `<`／等值／相鄰 float32、正負零與 subnormal、兩種 NaN default 路徑與多種 NaN payload、root 葉與零列、float64 bits 不同但 float32 相同、極端有限值（±max float32）、無有限對側值。
- 排序 tie、`max_examples=0`、非法 `max_examples`。
- Inf／溢位拒絕（以及恰好捨入為 max float32 的 float64 被接受）、輸入與模型不變、重複執行結果完全相同。
- 錯誤 model：array 長度／型別、bool 混入、split_indices 越界、字串／非有限門檻、tree id、num_nodes／num_feature／num_trees 不符、half leaf、相同 child、越界 child、指回 root、self loop、shared child、孤立 node、不含 root 的 cycle、空樹、各非支援模式與整數字串格式。
