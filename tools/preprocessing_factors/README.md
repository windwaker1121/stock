# 前處理因子隔離（exp-ratio → tanh）：固定模型 2×2 因子分析

## 目的

前一階段顯示：把 `legacy_exp_ratio`（`(exp(x)-exp(-x))/(exp(x)+exp(-x))`）換成 `numpy.tanh` 後，
同一個固定 XGBoost 模型的預測改變了。本階段把這個改變拆成兩個因子：

- **finite 因子**：基準矩陣 B 中「有限值」儲存格的數值改為 tanh 值（舍入差異、`-0.0`/`+0.0` 表示法等）。
- **missing 因子**：基準矩陣 B 中「NaN」儲存格（例如舊公式溢位產生的 NaN）改為 tanh 的有限值。

這是**固定資料、固定模型、固定執行環境**下的受控計算效果，**不是模型重新訓練**，也不是對 XGBoost、
獲利能力或實際訓練前處理的一般性結論。

## 四個狀態（遮罩只由 B 定義：finite = `isfinite(B)`、missing = `isnan(B)`；B 不得含 Inf）

| 狀態 | 代碼 | 有限儲存格來源 | NaN 儲存格來源 |
|---|---|---|---|
| `baseline` | 00 | B | B（NaN，保留 payload 位元） |
| `finite_only` | 10 | T | B（NaN，保留 payload 位元） |
| `missing_only` | 01 | B（保留原位元，含 `-0.0`） | T |
| `combined` | 11 | T | T |

建構方式：`B.copy()` 後以 `np.copyto(..., where=mask)` 只複製對應遮罩的儲存格，不做任何算術，
因此不會把 NaN 正規化。之後以 `uint64` 檢視逐位元驗證：

- `finite_only` 在有限格等於 T、在 NaN 格等於 B（payload 不變）；
- `missing_only` 在 NaN 格等於 T、在有限格等於 B（含有號零）；
- 重組：`where(finite, finite_only, missing_only)` 逐位元等於 T，`where(finite, missing_only, finite_only)` 逐位元等於 B。

任一項失敗即中止。四個狀態使用本階段自有 schema（`preprocessing-factor-state/1`），
不會冒用 `legacy_gate89` / `tanh_gate89` 等舊 variant 名稱。

## 使用方式

```
PYTHONPATH=/path/to/reference python3 factors.py \
  --manifest manifest.json --expected-manifest-sha256 <64 位小寫 hex> --output <新目錄>
```

manifest 必須是嚴格 JSON（拒絕重複鍵、NaN/Infinity），且**先驗證 SHA-256 再解析**：

```json
{"schema": "preprocessing-factors-input/1",
 "files": {"package":         {"path": "...", "sha256": "..."},
           "baseline_report": {"path": "...", "sha256": "..."},
           "baseline_matrix": {"path": "...", "sha256": "..."},
           "tanh_report":     {"path": "...", "sha256": "..."},
           "tanh_matrix":     {"path": "...", "sha256": "..."},
           "model":           {"path": "...", "sha256": "..."}}}
```

鍵集合必須完全相符。相對路徑以 manifest 所在目錄為基準。六個檔案全部以
`replay.read_verified` 讀取並驗證雜湊後，才開始解析任何一個。

## 驗證（任何不符即 fail-closed，exit 2）

- package：`replay.validate_package`（schema_version 1）＋ `variants.parse_package`（49 個有序特徵、89 個 gate 特徵、row_keys 已排序且唯一、shape）。
- 兩份先前報告：schema `stock_preprocess_variant_report/1`、status `successful`、variant 分別為 `legacy_gate89` / `tanh_gate89`、`variant_config` 必須等於 `variants.variant_config(...)` 產生的明確設定、六個 checks 全為 true。
- `variants.check_comparable`：inputs/model/reference/feature_names/execution/runtime 完全相同；設定差異只能是 `name/transform/formula/requirement`。
- 身分一致：package 雜湊 = `report.inputs.package_sha256`；模型雜湊 = `inputs.model_json_sha256` = `model.model_json_sha256` = `reference.hashes.exported_json`；`model.source_pickle_sha256` = `package.artifacts.active_model`；基準矩陣雜湊 = `package.matrix_sha256` = 報告 `matrix_sha256`；row_keys/shape/特徵順序完全相同。
- 矩陣：位元組長度 = N·F·8、無 Inf、NaN 計數與報告相符；T 必須全為有限值。
- 預測：有限、float32 精確、雜湊相符、列數一致。
- 模型：只把已驗證的 JSON 位元組以 `bytearray` 載入 `XGBRegressor`（`variants.load_model`），要求 166 rounds、`iteration_range=[0,166]`，並以 `replay.prepare` 強制 CPU 單執行緒。不載入 pickle、不訓練。
- 執行環境：`execution` 與 `variants.runtime_versions()` 必須與先前報告完全相同（同一 runtime/image）。
- 所有預測經 `replay.predict_checks`（wrapper 重複預測一致、Booster 預測一致）。
- **先**重現 B 與 T 的先前預測位元組（完全相同），**之後**才計算兩個混合狀態；任一端點不符即中止。

## 輸出（全部計算與序列化完成後才建立目錄；目錄已存在即拒絕）

```
<output>/{baseline,finite_only,missing_only,combined}/matrix.bin   # <f8, C order
<output>/{...}/report.json                                         # preprocessing-factor-state/1
<output>/summary.json                                              # 最後寫入，作為完成標記
```

`summary.json`（`preprocessing-factor-summary/1`）包含：

- 每個非基準狀態對 B：`variants.compare_matrices`、`variants.compare_scores`（共同選股、排名、月份統計與逐日資料）。
- `input_cell_diffs`：float64 有限格的數值差／位元差／僅有號零差；轉成 float32 後的同樣三項，以及「float64 有差但 float32 消失」的數量；NaN 轉換（both_nan、payload 位元差、nan→finite、finite→nan）另列。
- `prediction_diffs`：float32 預測的數值差、位元差、僅有號零差（有號零不算分數移動）。
- `endpoint_identity`：`combined` 的預測位元組是否等於 `missing_only`、`finite_only`、`baseline`（另附數值相等）。
- `interaction`：逐列 `Y11 − Y10 − Y01 + Y00`（由 float32 預測轉 float64 計算），非零數、最大絕對值、純交互作用列數、可加列數，以及所有在 10/01/11 中數值改變或交互作用非零之列的 key、四個分數、差值、位元差旗標。其他列的交互作用恰為 0。
- `limitations`：見下。

### 解讀提示

- 若完整 tanh 與 `missing_only` 相等，僅表示在已修正 NaN 的條件下加入有限值變化沒有額外分數影響；還需檢查 `finite_only` 與基準是否相同，以及交互作用是否為零，才能判斷本組資料中是否只有 NaN 修正產生觀察到的差異。
- 完整 tanh 與 `finite_only` 相等時亦然，不能只憑端點相等就排除另一個因素；相互抵消的效果仍可能存在。
- `interaction.nonzero_count > 0` 表示這組輸入的計算效果不具可加性，不論端點是否相等。
- 不假設所有有限差在 float32 都會消失；請看 `float32_cast` 的實際計數。

## 限制

- 單一固定模型、固定資料、固定 runtime 的受控計算效果；不是 XGBoost 或 tanh 的一般性結論。
- 與獲利、交易價值、回測無關。
- 不代表模型訓練時實際使用的前處理；未重新訓練或重新擬合。
- `finite_only`、`missing_only` 是診斷用人工混合輸入，不是本專案正式前處理契約。
- 遮罩只依 B 的 NaN 位置定義，不推論每個 NaN 的成因。
- 選股／排名摘要使用 variants.py 的診斷規則（第二高分以上、含同分），不是策略。

## 測試

```
PYTHONPATH=/path/to/reference:. python3 -m unittest -v test_factors
```

測試全部是合成資料，不需要真實資料或模型，也不呼叫 XGBoost（以確定性的假打分函式代替）。涵蓋：
遮罩分離（含 NaN payload 與有號零）、重組與竄改偵測、Inf／非有限 T／shape／dtype／空矩陣拒絕、
位元差 vs 數值差的有號零計數、微小有限差在 float32 保留或消失、合成四組預測的因子交互作用
（含只有交互作用的列）、重排／重複 key 拒絕、報告／雜湊／模型／特徵／設定不符拒絕、
manifest 嚴格性與先驗雜湊、端點預測不符時在計算混合狀態前中止、輸出覆寫拒絕。

Claude 交付 15 項合成測試；Codex 審查另補一項「端點相等但交互作用抵消」案例，共 16 項。實際驗收見 報告（本機紀錄）。
真實執行另需 `pyarrow` 與 `sklearn`（`variants.runtime_versions` 會匯入）。
