# 離線真實 XGBoost 模型重播與分數／選股比較（`replay.py`）

本工具在**完全離線**環境下，以呼叫端提供、已鎖定雜湊的輸入，重播真實 XGBoost 模型的預測分數，並比較兩份重播報告的分數與每期選股結果。

- 不訓練模型、不連網、不存取資料庫、不 import 任何策略程式碼。
- 不計算任何投資報酬。
- 不掃描目錄，也不覆寫既有檔案：輸出目錄或檔案必須是**新的**，已存在時直接拒絕，不做任何修改。
- numpy／pandas／xgboost 只在 `_runtime()` 裡延遲匯入，所以 `compare` 以及所有單元測試只需要 Python 標準函式庫。

目標執行環境（兩組）：

| 環境 | Python | NumPy | pandas | XGBoost |
|---|---|---|---|---|
| A（基準） | 3.7 | 1.19.5 | 0.24.2 | 1.6.0 |
| B | 3.11 | 1.26.4 | 2.2.3 | 2.1.4 |

## 對應的原始行為

- 受信任的模型 pickle 是一個 regressor list；V3 只用 `list[0]`。
- 以依特徵順序排列的 `DataFrame`（dtype float64，保留 NaN）呼叫 `.predict`。
- 每個日期選出 `score >= 第二高分數` 的股票（同分全部納入，所以可能超過 2 檔）。「第二高分數」指同一日期所有分數由大到小排序後的第 2 個值（含重複值）。
- 原本的 rank pickle 雖然在 V3 啟動時會載入，但 `xgbs=[]`、實際沒有用到，因此**本工具不載入**。唯一允許的模型是 package 裡 `artifacts.active_model` 雜湊對應的那一個。

## 輸入：package.json 與矩陣

package.json 由呼叫端信任，並透過 CLI 參數鎖定 sha256。**先驗證雜湊，再解析 JSON。** 必要欄位如下（可以有額外欄位）：

- `schema_version`：整數 1（不接受 bool）
- `baseline_mode`：`legacy_compatibility`
- `feature_names`：非空、不重複、有順序的字串 list
- `gate_features`：非空、不重複的非空字串 list，必須包含全部 `feature_names`
- `matrix_dtype`：`'<f8'`
- `preprocessing_id`：非空字串
- `nan_policy`：`'allow'`
- `artifacts.active_model`：sha256 雜湊
- `shape`：`[N, F]`，兩個值都必須是正整數，不接受 bool 或 float，且 `F == len(feature_names)`
- `matrix_sha256`：矩陣的 sha256
- `row_keys`：`[[YYYY-MM-DD, stock_id], ...]`
  - 長度為 N
  - 日期必須是合法日期
  - 依 (date, stock_id) 字串**嚴格遞增**，同時保證不重複且為正規順序

矩陣是 little-endian、row-major 的 float64 二進位檔：

- 先檢查長度是否等於 `N*F*8`，再驗證 sha256，兩項都通過後才解碼。
- 允許 NaN，禁止 Inf。

所有 sha256 一律使用 64 字元的**小寫** hex。

## 子命令

### 1. `pickle`：基準重播

```
python3 replay.py pickle --package P --expected-package-sha256 H --matrix M \
    --model MODEL.pkl --allow-trusted-model-pickle --output NEWDIR
```

執行步驟：

1. 檢查必須帶 `--allow-trusted-model-pickle`。
2. 驗證 package 與矩陣。
3. 確認模型位元組的 sha256 等於 `artifacts.active_model`。**通過後**才對這份已驗證的位元組做 `pickle.loads`。
   - 載入後才檢查型別無法建立安全性。pickle 必須由呼叫端隔離並確認可信，本工具只負責雜湊比對。
4. 檢查載入結果：必須是非空 list，且 `list[0]` 的型別恰好是 `xgboost.XGBRegressor`（子類別或其他型別一律拒絕）。另外記錄 `collection_len`、`index=0` 與型別名稱。
5. 檢查 booster 必須是 `gbtree`。`dart`、`gblinear` 這一階段都拒絕。
6. 驗證特徵：`booster.feature_names` 必須**完全等於** package 的 `feature_names`，且 `num_features == F`，絕不取交集。
7. 強制使用單執行緒 CPU：
   - 兩種版本都設定 wrapper `n_jobs=1` 與 booster `nthread=1`。
   - XGBoost < 2：另外設定 `predictor=cpu_predictor`、`gpu_id=-1`。
   - XGBoost ≥ 2：另外設定 `device=cpu`。

   這些設定不改動樹或權重，不做重新訓練或正規化，也不補缺漏的 sklearn 屬性（缺屬性時直接明確失敗）。同時記錄設定前後的 booster config JSON，以及實際生效的 CPU 控制值。
8. 預測檢查：
   - 呼叫 `wrapper.predict(DataFrame)` 兩次。結果的 shape 必須是 `(N,)`、型別 float32、全部有限值，且兩次的位元組完全相同。
   - 再執行 `booster.predict(DMatrix(frame, feature_names, nthread=1, missing=wrapper.missing), iteration_range=...)`。若有 `best_iteration` 屬性，範圍是 `(0, best_iteration+1)`，否則是 `(0, 0)`，也就是全部的樹。結果必須與 wrapper 的輸出位元組完全相同，否則明確失敗。
9. 匯出模型：`wrapper.save_model(NEWDIR/model.json)`。接著用新的 `XGBRegressor` 執行 `load_model`，套用同樣的 CPU 控制，再驗證特徵、`best_iteration`／iteration_range，以及預測與重複預測，結果必須與 pickle wrapper 位元組完全相同。這一步用來確認同一執行環境內的序列化一致性。

### 2. `json`：跨版本重播已匯出的 JSON 模型

```
python3 replay.py json --package P --expected-package-sha256 H --matrix M \
    --model model.json --reference BASE_REPORT --expected-reference-sha256 RH --output NEWDIR
```

執行步驟：

1. reference 必須是 `pickle` 模式且成功的報告，同樣先驗證雜湊再解析。它的 package、matrix、source_pickle、features、row_keys 與 shape 都必須和目前輸入一致。
2. 模型 JSON 的 sha256 必須等於 reference 的 `exported_json`。
3. 為了避免檔案在檢查與使用之間被替換，會把已驗證的位元組寫入 `NEWDIR/verified_model.json`，再次驗證雜湊後才 `load_model`。
4. 之後執行與 `pickle` 相同的特徵、CPU、iteration_range 與預測檢查，且 iteration_range 必須和 reference 相同。
5. 這個子命令**完全不使用 pickle**，也不要求套件版本相同。

### 3. `compare`：比較兩份報告（只用標準函式庫）

```
python3 replay.py compare --left A --right B --output NEWFILE [--atol 0] [--rtol 0] [--allow-rank-changes]
```

**驗證報告。** 兩份報告都必須符合以下條件：

- `schema` 是 `real-model-replay/1`，`status` 是 `ok`。
- 四個 `hashes` 都齊全。
- 特徵、row_keys 與 shape 合法。
- `predictions` 長度為 N，每個值都是 JSON float、有限且可以精確表示為 float32（不接受 bool、int 或字串）。
- `predictions_sha256` 與內容相符。
- JSON 中不可有重複 key、NaN／Infinity 或溢位的數值（例如 `1e400`）。

**一致性檢查。** 以下項目左右兩份必須相同，否則視為無效（exit 2）：

- package、matrix、source_pickle、exported_json 四個雜湊
- 特徵順序
- 列順序
- shape
- iteration_range

**數值比較。** 計算以下指標：

- `exact_bits`：float32 位元組是否完全相同
- `bit_differing_count`：位元組不同的筆數
- `value_differing_count`：數值不同的筆數（正負零視為相等）
- `outside_tolerance_count`：超出容差的筆數
- `max_abs_diff`、`rmse`

容差條件為 `|l-r| <= atol + rtol*|l|`。

**每期選股。** 每個日期至少要有 2 檔股票，否則視為無效。每個日期記錄：

- `threshold` / `second_score`
- `selected`：依 stock_id 排序
- `count_selected`、`ties_at_second`
- `gap_2nd_3rd`：只有 2 檔時為 `null`
- `fixed_top2`：依 `(-score, stock_id)` 排序取前 2 檔，**僅作為診斷**，不影響結果
- 完整排名會在記憶體中比較；報告保存排名不同的日期與變動位置數，不重複輸出完整股票池排序

**判定。** 分數門檻一律使用精確比較，不用 isclose。

- `status = pass` 的條件：`numerical`、`selection` 都為真，而且 `rank` 為真或帶了 `--allow-rank-changes`。
- 即使數值在容差內，只要選股集合改變就是 `fail`。
- 預設情況下，持股以外的排名變動也算 `fail`，以確保可重現性。
- 正負零（±0.0）的位元不同時，`exact_bits=false`，但數值與選股仍可判定為通過。

報告中的 `flags` 包含 `exact_bits`、`numerical`、`selection`、`rank`、`fixed_top2`，各自獨立判斷。

## 報告格式

成功時寫入 `NEWDIR/report.json`，主要欄位如下：

- `schema`、`status`、`mode`（`pickle` 或 `json`）
- `hashes`：`package`、`matrix`、`source_pickle`、`exported_json`。`source_pickle` 是所有重播共用的模型身分。
- `runtime`：各套件版本
- `execution`：`n_jobs`、`booster_params`、`iteration_range`、`missing`、`effective_cpu_controls`
- `model`：booster 種類、`num_boosted_rounds`、`best_iteration`、booster attributes、設定前後的 config。不會輸出完整的原始 pickle metadata。
- `feature_names`、`row_keys`、`shape`
- `prediction_dtype: '<f4'`、`predictions`：Python float list
- `predictions_sha256`：以 little-endian f4 打包後的雜湊
- `checks`

`checks` 的 key 集合**依模式固定且必須完全一致**，每個值都必須是 JSON `true`：

- `pickle`：`repeat`、`booster`、`json_roundtrip`
- `json`：`repeat`、`booster`。JSON 模式不能帶 `json_roundtrip`，因為 reference 已經涵蓋這項檢查。

## 錯誤處理與結束碼

任何階段失敗時，都會輸出 `status: error`（compare 為 `invalid`），並附上 `phase` 與精簡的 `message`。不會產生假的成功報告。

- `pickle`／`json`：
  - 成功 → exit 0，失敗 → exit 2。
  - 如果輸出目錄是本次新建立的，錯誤報告會寫入該目錄。
  - 如果輸出路徑已存在，只把錯誤印到 stdout，不修改任何既有內容。
- `compare`：pass → exit 0；fail → exit 1；輸入無效 → exit 2。
- 參數錯誤也會以 JSON 格式輸出，並以 exit 2 結束。
- XGBoost 的原始 stderr 警告不會被攔截，由上層流程收集。

## 測試

```
python3 -m unittest -v test_replay.py
```

- 測試只使用 `unittest` 標準函式庫、合成資料與暫存目錄，不訓練任何模型，也不使用實際檔案。
- 涵蓋範圍包括：
  - 比較器的各種驗證與判定
  - CLI 結束碼，以及不修改既有輸出
  - package 與矩陣的雜湊和格式檢查
  - 缺少 pickle 旗標或雜湊不符時，絕不會呼叫 `pickle.loads` 或匯入 runtime（以 mock 確認）
- 真實模型的載入、匯出與 JSON 往返一致性，需由上層流程在兩組實際環境中，用隔離的真實檔案執行驗證。
- Claude 原交付含 20 項合成測試；Codex 補上預測樹範圍驗證、篩選欄位包含關係與數值差異計數。21 項測試已在兩組固定容器通過。
- 真實模型也已驗證：12,098 筆預測逐位元一致，12 個月份排名與門檻選股集合一致。另以獨立程式確認原模型未修改的 `auto` 路徑與受控 CPU 設定相同。完整限制與來源見 驗收報告（本機紀錄）。

## 已知限制

- 這一階段只支援 `XGBRegressor` 加 `gbtree`。
- 不處理類別特徵，也不支援 GPU。
- `gate_features` 驗證格式與包含關係；本工具不重新計算篩選或前處理，矩陣必須事先準備並驗證。
- iteration range 必須由第 0 輪開始，停止值為非負整數；`[0, 0]` 表示全部輪數。本次真實模型的範圍為 `[0, 166]`。
- 固定容器使用 `--network none --read-only`、非 root、單 CPU 與記憶體限制；舊 pandas 需要可寫的 `/tmp` 記憶體掛載及 `MPLCONFIGDIR`。映像 ID 與版本保存在驗收報告；不得將整個含憑證的來源目錄掛入驗證容器。
