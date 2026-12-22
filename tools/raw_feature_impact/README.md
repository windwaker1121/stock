# price-feature-overlay：18 欄部分重建替換工具

## 用途

以原始行情重建的 18 欄 sampled 特徵，取代原快取（例如 115 欄）中的同名 18 欄，
其餘欄位（例如 97 欄）原封不動沿用原快取，產生「候選混合快取」。

這是**部分重建**（`full_feature_rebuild=false`）：只有 18 欄來自重建，其他欄仍是舊快取。

```python
from overlay import apply_block, FEATURES, OverlayError
new_df, report = apply_block(source, matrix, row_keys, list(FEATURES))
```

- `source`：原快取 DataFrame。index 為 `date`/`stock_id` 兩層 MultiIndex（層序可互換），
  所有欄位須為 native float64（float32、object、nullable `Float64` 一律拒絕，不轉型）。
- `matrix`：shape `(len(row_keys), 18)` 的 native float64 ndarray，欄序必須為 `FEATURES`。
  NaN/±inf 照原樣寫入，不填補。可為非 contiguous。
- `row_keys`：`[["YYYY-MM-DD", "stock_id"], ...]`，與 `source.index` 必須一對一；
  順序可與 source 不同，工具**依鍵對齊**，不依列位置覆寫。`"0050"` 不會被轉成數字。
- `feature_names`：必須恰為 `FEATURES` 有序 list。

輸出 `new_df` 的 index、columns 順序與 source 完全相同；非 18 欄逐位元不變（含 ±0 與 NaN payload）。
任何錯誤都拋出 `OverlayError`，且不修改任何輸入。

## report

純 Python dict，可 `json.dumps(report, allow_nan=False)`。主要欄位：
`schema`、`status`、`rows`、`total_feature_count`、`replaced_feature_count`、
`cached_feature_count`、`feature_names`、`row_order_preserved`、
`untouched_columns_bit_identical`、`matrix_row_order_matched_source`，
以及 `feature_comparisons[欄名]` 的新舊差異統計（finite 數值差、位元差、NaN/±inf 遮罩差、
NaN 編碼差、`max_abs_difference`、`overflow_count`）。相同 NaN 不算數值差；
相減溢位時 `max_abs_difference` 為 `null` 並記入 `overflow_count`。

## 範圍與限制（重要）

- **沒有驗證 hash**：本工具不讀檔、不計算也不比對任何 hash。來源資料的固定與綁定，
  由上層（Codex 既有驗收流程）負責。
- **不是來源證明**：`point_in_time_verified=false`、`source_hash_verified=false`。
  工具只確認「鍵對齊與替換」正確，不保證重建值無前視偏差。
- **不宣稱模型結果相同**：`model_output_equivalence_claimed=false`；不做前處理、gate、推論。
- 無 IO、CLI、網路。

## 測試狀態

`test_overlay.py` 為 unittest（合成資料，不依賴檔案或模型）。
**14項測試已在固定 Python 3.11.16／NumPy 1.26.4／pandas 2.2.3容器通過**；原交付程式與測試未修改。於儲存庫根目錄可執行
`python -m unittest discover -s tools/raw_feature_impact -p 'test_*.py' -v`。

完整控制實驗與獨立驗算見本批證據（本機紀錄）：替換18欄後，12,098筆分數與12個月排名／選股不變。此結論只適用於已固定的本批模型及資料，不是此純函式對其他輸入的保證。
