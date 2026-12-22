# feature-lineage 結構一致性檢查器

Issue 1「來源盤點」的本機延伸工具。**公開發布暫停**，僅供本機使用。

`check_lineage.py` 檢查「候選特徵來源 catalog」與以下輸入在結構上是否一致：固定月頻 package、原碼行範圍，以及已記錄的 TA-Lib metadata。

它**不**證明快取是由這份原碼產生，**不**計算任何特徵，也**不**證明 point-in-time（PIT）或訓練資料來源。成功狀態固定為 `catalog_valid_pit_unverified`。

需求：Python 3.11 以上，只用標準函式庫。

## 用法

```bash
python3 -I check_lineage.py \
  --manifest /path/to/inputs/manifest.json \
  --expected-manifest-sha256 <64 位小寫 hex> \
  [--require-pit]
```

- 成功時只在 stdout 印出 JSON 報告，exit 0。報告是 deterministic 的：`sort_keys=True`、`allow_nan=False`、`ensure_ascii=True`、`indent=2`。
- 失敗時 stdout 不輸出任何內容，stderr 印出 `{"error": <code>, "detail": <說明>}`，exit 2。
  - 意外例外（`internal_error`）也照這個方式處理，不會印出成功。
- `--require-pit`：先做完整驗證。
  - catalog 不合法：回報對應錯誤。
  - catalog 合法：仍然回報 `unavailable_feature_lineage`，exit 2。
  - 本版本沒有任何方式能開啟 PIT。`--require-pit=true` 這類寫法會被當成 `usage_error`。
- 不提供 `--help`，也不接受參數縮寫（`allow_abbrev=False`）。
- 工具只讀取輸入，不寫任何檔案。

### 錯誤代碼

| code | 意義 |
|---|---|
| `usage_error` | 參數錯誤，或期望雜湊不是 64 位小寫 hex |
| `io_error` | 檔案不存在、無法開啟或檔案過大（上限 64 MiB） |
| `unsafe_path` | 符號連結或非一般檔案（目錄、FIFO、裝置） |
| `manifest_hash_mismatch` | manifest 位元組的 SHA-256 與 `--expected-manifest-sha256` 不符 |
| `invalid_json` | JSON 有問題：不是 UTF-8、有 BOM、語法錯誤、重複 key、`NaN`/`Infinity`、浮點溢位，或整數超出 int64 |
| `invalid_manifest` | manifest schema 不符 |
| `file_hash_mismatch` | 某個輸入檔的 SHA-256 與 manifest 不符 |
| `invalid_source` | 原碼不是合法 UTF-8 |
| `invalid_package` | package 欄位不符 |
| `invalid_metadata` | metadata 結構不符 |
| `metadata_source_mismatch` | `metadata.source_sha256` 不等於 manifest 中 v3 的雜湊 |
| `invalid_catalog` | catalog 結構、evidence、risk 或 TA-Lib 一致性錯誤 |
| `unavailable_feature_lineage` | 使用了 `--require-pit` |
| `internal_error` | 意外例外（`detail` 只放例外型別名稱） |

## 處理順序

1. 以 `dir_fd` 開啟 manifest 所在目錄，再讀取 manifest。
   - 先 `lstat` 檢查：拒絕 symlink 與非一般檔案。
   - 以 `O_NOFOLLOW|O_NONBLOCK` 開啟，再用 `fstat` 確認是同一個一般檔案後才讀取（避免 FIFO 阻塞）。
2. 先比對 manifest 的 SHA-256，**通過後才 parse**，接著驗證 manifest schema。
3. 依固定 basename 從同一目錄讀取六個檔案，每個只讀一次。
4. **六個檔案的雜湊全部比對完成後**，才 parse 任何 JSON 或切原碼行。
5. 驗證順序：原碼 UTF-8 → package → metadata → catalog，最後產生報告。

原碼只以位元組讀取並雜湊，**絕不** import、exec 或 eval。

## 輸入 schema

### manifest（`feature-lineage-input/1`）

```json
{"schema": "feature-lineage-input/1",
 "files": {
   "package":     {"path": "package.json",    "sha256": "<hex64>"},
   "catalog":     {"path": "catalog.json",    "sha256": "<hex64>"},
   "v3":          {"path": "v3.py",           "sha256": "<hex64>"},
   "finlab_init": {"path": "finlab_init.py",  "sha256": "<hex64>"},
   "ml":          {"path": "ml.py",           "sha256": "<hex64>"},
   "metadata":    {"path": "metadata.json",   "sha256": "<hex64>"}}}
```

- key 必須完全相符，多或少都拒絕。
- `path` 必須正好是上表的 basename，拒絕 `./x`、`../x`、子目錄、絕對路徑、大小寫不同或多空白等變體。
- 雜湊必須是 64 位小寫 hex。
- 六個檔案必須與 manifest 位於同一目錄。

### package（只驗部分欄位）

- `schema_version` 必須是整數 `1`（`true`、`1.0` 都拒絕）。
- `baseline_mode` 必須是 `legacy_compatibility`。
- `preprocessing_id` 必須是 `v3-exp-ratio-f64-gate89-model49-v1`。
- `feature_names`：49 個非空、唯一的字串。
- `gate_features`：89 個非空、唯一的字串。
- model 必須是 gate 的子集合，順序原樣保留並輸出。
- 其他欄位（如 `shape`、`artifacts`、`row_keys`）不檢查。

本工具**不能**取代既有的完整 package validator。

### catalog（`feature-lineage-catalog/1`）

頂層 key 必須完全是：`schema`、`source_status`、`claims`、`model_features`、`gate_features`、`features`、`risks`。

- `source_status` 必須是 `candidate_source_not_cache_provenance`。
- `claims` 必須正好有 `cache_provenance_verified`、`point_in_time_verified`、`feature_values_rebuilt` 三個 key，值都必須是 JSON `false`（`0`、`null` 都拒絕）。
- `model_features`、`gate_features` 必須與 package 的兩個 list 逐項相同（含順序）。
- `features`：至少 89 項，名稱唯一，必須涵蓋所有 gate 特徵。可以列出非 gate 特徵。

每個 feature 的 key 必須正好是：`name`、`family`、`raw_inputs`、`formula`、`history`、`talib`、`evidence`、`risks`。

- `family` 只能是 `mom`、`bias`、`acc`、`rsv`、`sma`、`kd`、`valuation`、`lagged_price`、`talib` 之一。
- `raw_inputs`：非空、唯一、已排序的字串 list，值只能是 `open`、`close`、`high`、`low`、`volume`、`pe`、`pn`、`dy`、`rev`。
- `formula`：非空字串。內容由作者審查，工具不宣稱證明其語意，報告也不輸出 formula。
- `history` 的 key 必須正好是 `unit`、`lookback_rows`、`min_observations`、`finite_window_proven`、`notes`：
  - `unit` 是 `aligned_price_rows` 或 `aligned_revenue_rows`。
  - `lookback_rows` 與 `min_observations` 是非負整數或 `null`（拒絕 bool）。`min_observations` 不是 `null` 時必須 ≥ 1。
  - `finite_window_proven` 必須是 bool。
  - `notes` 是非空字串。
  - 這些 rows 是候選算法的觀測列數，**不是** calendar days 或交易日，也不證明歷史資料可用。
- `evidence`：非空 list，每項 key 必須正好是 `source`、`line_start`、`line_end`、`sha256`：
  - `source` 只能是 `v3`、`finlab_init`、`ml` 之一。
  - 行號必須是正整數（非 bool），且 `1 ≤ start ≤ end ≤ 檔案行數`。
  - 雜湊算法：`sha256(b''.join(src.splitlines(keepends=True)[start-1:end]))`，不做換行正規化（CRLF 保持原樣）。
  - 每個 feature 至少要有一筆 `v3` evidence。
- `risks`：已在頂層 `risks` 註冊的 id，不可重複，可以是空 list。

#### `talib`

- family 是 `sma`、`kd`、`talib` 時，`talib` 必須是 object；其他 family 必須是 `null`。
- object 的 key 必須正好是 `function`、`outputs`、`parameters`、`lookback`：
  - `outputs`：非空、唯一的字串 list。
  - `parameters`：dict。
  - `lookback`：非負整數。
- 各 family 的函式限制：
  - `sma` family 必須用 `SMA`；非 `sma` family 不得用 `SMA`。
  - `kd` family 必須用 `STOCH`，`outputs` 集合必須恰為 `{slowk, slowd}`。
- 與 metadata 的比對：
  - `function` 必須存在於 `metadata.functions`。
  - `outputs` 必須是 `metadata.functions[fn].output_names` 的子集合。
  - `raw_inputs` 必須等於 `metadata.functions[fn].input_names` 各值 flatten 後去重排序的結果。
- `SMA`（覆寫預設參數）：
  - `parameters` 必須正好是 `{"timeperiod": <正整數>}`。
  - `metadata.sma[str(timeperiod)]` 必須存在，`parameters`（深度、嚴格型別比較）與 `lookback` 都要和該 entry 相同。
  - 輸入與輸出名稱仍取自 `metadata.functions["SMA"]`，所以 metadata 必須包含 `SMA` 函式 entry。
- 其他函式：`parameters` 與 `metadata.functions[fn].parameters` 做深度、嚴格型別比較（int、float、bool 不混同），`lookback` 也必須相同。
- 工具**不**檢查 `history.lookback_rows` 是否等於 TA-Lib lookback（例如 kd 另外有 rolling），這部分屬於人工審查。

#### 頂層 `risks`

- 每項 key 必須正好是 `id`、`description`、`evidence`。
- `id` 是非空字串且唯一，`description` 是非空字串。
- `evidence` 的規則與 feature 相同，但不強制要有 v3 evidence。
- feature 引用未註冊的 id 會被拒絕。

### metadata（`feature-lineage-probe/1`）

- 必須包含 `schema`、`runtime`、`source_sha256`、`functions`、`sma`、`probes`。不要求頂層 key 完全相符，`runtime` 與 `probes` 的內容不檢查。
- `source_sha256` 必須等於 manifest 中 v3 的雜湊。
- `functions[name]` 必須包含：
  - `input_names`：非空 dict，值是字串或字串 list。
  - `output_names`：非空字串 list。
  - `parameters`：dict。
  - `lookback`：非負整數。
- `sma` 的 key 是正整數十進位字串（例如 `"20"`，`"05"` 拒絕）。每個值必須包含 `parameters`（dict）與 `lookback`（非負整數）。
- validator 不執行 TA-Lib，也不驗證這些外部 probe 證據的真偽。

## 輸出報告（`feature-lineage-report/1`）

- **基本資訊**：`status`、`schema`、`input_hashes`（manifest 加六個 role）、`model_features`、`gate_features`（原順序）。
- **數量**：`model_feature_count`、`gate_feature_count`、`gate_only_count`、`catalog_feature_count`、`extra_non_gate_count`。
- **`per_feature`**（依 catalog 順序）：
  - `name`、`family`、`raw_inputs`、`history`、`talib`、`risk_ids`
  - `in_model`、`in_gate`、`model_index`、`gate_index`（不在其中時為 `null`）
  - `evidence`：只含 source、行號與 sha256
  - `source_evidence_verified: true`：僅表示行範圍與位元組雜湊相符，**不**表示語意已驗證。
- **統計**：
  - `counts_by_family`：`all`、`gate`、`model` 三組，列出全部 9 個 family（包含 0）。
  - `raw_input_usage`：每個 input 在 `all`、`gate`、`model` 下的 `count` 與排序後的 `names`。
  - `risk_summary`：依註冊順序列出 `id`、`description`，以及 `affected_feature_counts` 的 `all`、`gate`、`model`（可以是 0）。
- **聲明**：`claims` 三個值固定為 `false`；`limitations` 明列限制，見下節。

報告不包含原碼內容或原碼片段，只有雜湊與行號。

## 明確限制

- source candidate != cache provenance：catalog 指向的原碼只是候選來源，不代表快取由它產生。
- package hash verifies binding not semantics：雜湊只綁定位元組，不驗證語意。
- metadata is recorded probe data not independently authenticated：metadata 是記錄下來的 probe 資料，沒有獨立驗證。
- historical availability unknown：歷史可用性（PIT）未知。
- no actual feature rebuild：沒有實際重建任何特徵值。
- TA-Lib lookback not certified finite-history bound：TA-Lib lookback 不保證是有限歷史的上界。
- row lags not calendar/trading days：列數延遲不是日曆日或交易日。
- formula 只經作者審查，不經機器驗證。

## 測試

測試檔為 `test_check_lineage.py`，使用標準函式庫 `unittest` 和合成資料，不需要 pandas、numpy、模型或 TA-Lib。

```bash
python3 -m unittest discover -s tools/feature_lineage -p 'test_*.py' -v
```

（請在儲存庫根目錄下執行。）

**驗收：Codex 已執行42項測試，在本機 Python 3.13.13及固定容器 Python 3.11.16皆通過；另有9組實際 CLI 拒絕案例通過。** 初次執行發現一處測試 fixture 被前一案例改寫，已修正保存 SMA 的時點；檢查器實作未修改。真實115欄 catalog 的兩次輸出逐位元一致，詳見驗收證據（本機紀錄）。

涵蓋範圍：

- **合法輸入**：計數與順序、SMA override、kd 與 talib 合法範例、輸出 deterministic、報告不含原碼文字、不執行原碼（合成原碼含 `raise` 與寫入 marker 的程式碼）、輸入檔未被修改、以 subprocess 執行 CLI。
- **CLI**：`--require-pit` 拒絕、參數錯誤、意外例外不印成功。
- **先雜湊後 parse**：manifest 與六個檔案都驗證。
- **嚴格 JSON**：重複 key、`NaN`/`Infinity`、溢位。
- **manifest**：schema、路徑變體與 traversal、symlink、目錄、FIFO。
- **package、catalog、history**：精確 schema、型別，以及 bool 被當成整數的情況。
- **evidence**：行界、雜湊、換行不正規化、UTF-8、v3 必要。
- **risks**：未註冊與重複。
- **metadata**：source hash 與結構。
- **TA-Lib**：family 規則、inputs、outputs、預設參數嚴格比較、lookback、SMA override。

所有失敗案例都會確認 stdout 為空且 exit 2。
