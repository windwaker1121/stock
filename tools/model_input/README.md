# check_input：已準備模型輸入矩陣的嚴格檢查器

本工具檢查一份**已經準備好**的月度模型輸入矩陣（二進位檔），確認它和「呼叫端信任的 contract」、「package 描述檔」以及凍結的來源 artifact 雜湊值完全一致。

**本工具不做的事：**

- 不執行模型、不推論、不訓練、不交易；
- 不重算前處理，也不是原始資料轉換器；
- 不驗證時間點（point-in-time）可得性；
- 不反序列化任何 artifact。artifact 可能是 pickle，但只讀取 bytes 計算 SHA-256，絕不載入或執行；
- 不提供任何投資或財務判斷。

報告固定包含 `model_executed=false`、`preprocessing_recomputed=false`、`point_in_time_verified=false`。

需求：Python 3.11 以上，只用標準函式庫。

## 使用方式

```bash
python tools/model_input/check_input.py \
  --contract contract.json \
  --package package.json \
  --matrix matrix.bin \
  --artifact code=PATH --artifact model=PATH \
  --artifact raw_cache=PATH --artifact universe=PATH
```

- contract 裡的每個 artifact 都要用 `--artifact NAME=PATH` 提供一次。名稱重複、少給或多給都會判定失敗。
- 只讀取明確指定的路徑，不掃描目錄；所有檔案都以唯讀方式開啟，artifact 以串流方式計算雜湊。
- 報告以 JSON 輸出到 stdout。通過時 exit code 為 `0`，其他情況一律為 `2`，包括驗證失敗、JSON 無效、I/O 錯誤和參數錯誤。這些錯誤都不會輸出 traceback，也不會被判定為通過。

Python API：`check_input.validate(contract, package, matrix_bytes, artifact_hashes) -> dict`。這是純函式，不存取檔案系統。

## contract 格式（呼叫端信任的參考）

除了 `description`（字串，選填）之外，不接受未知欄位。

| 欄位 | 規則 |
|---|---|
| `schema_version` | 整數 `1`（`true`、`"1"`、`1.0` 都不接受） |
| `baseline_mode` | 只接受 `"legacy_compatibility"`；任何宣稱嚴格 PIT 的模式一律拒絕 |
| `feature_names` | 模型特徵欄，有順序、不重複、元素為非空字串 |
| `gate_features` | legacy dropna gate 使用的欄位，有順序、不重複、非空，且必須是 `feature_names` 的超集合 |
| `matrix_dtype` | 只接受 `"<f8"` |
| `preprocessing_id` | 非空字串 |
| `nan_policy` | `"allow"` 或 `"reject"` |
| `artifacts` | 非空物件：邏輯名稱 → 小寫 64 位十六進位 SHA-256 |

```json
{
  "schema_version": 1,
  "baseline_mode": "legacy_compatibility",
  "feature_names": ["feat_alpha", "feat_beta"],
  "gate_features": ["gate_only", "feat_alpha", "feat_beta"],
  "matrix_dtype": "<f8",
  "preprocessing_id": "prep-v1",
  "nan_policy": "allow",
  "artifacts": {"code": "<sha256>", "model": "<sha256>", "raw_cache": "<sha256>", "universe": "<sha256>"}
}
```

### gate 欄位與模型特徵的區別（89 對 49）

在原本的 legacy 流程中，會先依一組較大的 gate 欄位做 dropna 篩選，決定哪些列保留下來，之後才選出實際餵給模型的特徵。實際案例中 gate 欄位有 89 個，模型特徵有 49 個；測試則用合成的 3 個 gate 對 2 個特徵。因此本工具**不要求**兩份清單相等，只要求 gate 清單涵蓋所有模型特徵。矩陣只包含 `feature_names` 的欄位，欄位順序和 `feature_names` 相同。

## package 格式

除了 `description` 之外，不接受未知欄位。

- `schema_version`：整數 `1`。
- `baseline_mode`、`feature_names`、`gate_features`、`matrix_dtype`、`preprocessing_id`、`nan_policy`、`artifacts`：必須和 contract **完全相同**，包括清單順序和型別。順序不同也會被拒絕，工具不會自動重排。
- `row_keys`：非空陣列，每個元素是 `[date, stock_id]`。
  - `date` 必須是嚴格的 `YYYY-MM-DD` 格式，而且是真實存在的日曆日期。它只是 legacy 訊號標籤，**不是**真正的資料公布時間。
  - `stock_id` 是非空字串，可以是任意 Unicode。
  - `(date, stock_id)` 不可重複，並且必須先依 date、再依 stock_id 嚴格遞增（以字元碼位順序比較）。同一天可以有多檔股票。
- `shape`：`[row_count, feature_count]`，兩者都是正整數（布林值不算整數）。必須等於 `len(row_keys)` 和 `len(feature_names)`。
- `matrix_sha256`：矩陣檔的小寫 64 位十六進位 SHA-256。

```json
{
  "schema_version": 1,
  "baseline_mode": "legacy_compatibility",
  "feature_names": ["feat_alpha", "feat_beta"],
  "gate_features": ["gate_only", "feat_alpha", "feat_beta"],
  "matrix_dtype": "<f8",
  "preprocessing_id": "prep-v1",
  "nan_policy": "allow",
  "artifacts": {"code": "<sha256>", "model": "<sha256>", "raw_cache": "<sha256>", "universe": "<sha256>"},
  "row_keys": [["2024-01-31", "1101"], ["2024-01-31", "2330"]],
  "shape": [2, 2],
  "matrix_sha256": "<sha256>"
}
```

JSON 解析很嚴格：重複的 key、`NaN`、`Infinity`，以及數值溢位成無限大（例如 `1e999`）都會直接失敗。

## 矩陣格式

- 小端序（little-endian）、row-major、連續排列的 IEEE 754 float64（`<f8`）。
- 檔案位元組長度必須剛好等於 `rows × features × 8`。檔案被截斷或尾端多出位元組都會拒絕。因此 float32 檔案（長度只有一半）也會被拒絕。
- 工具會重新計算 SHA-256，並和 `package.matrix_sha256` 比對，任何一個位元不同都會失敗。
- legacy 轉換之後留下的 NaN **不會被填補或替換**，也不會被轉成 float32。工具只計算 NaN 數量（`nan_count`）：`nan_policy="reject"` 時只要出現 NaN 就失敗，`"allow"` 時只回報數量。
- `+Inf` 和 `-Inf` 不論 `nan_policy` 為何一律拒絕。

## 報告

報告欄位包括：`status`（`pass`/`fail`）、`errors`、`row_count`、`feature_count`、`nan_count`、`inf_count`、`matrix_sha256`（實際計算值）、`matrix_byte_length`、`contract_sha256`（contract 正規化 JSON 的雜湊）、`input_file_sha256`（只有 CLI 會提供）、上述三個固定為 false 的旗標，以及 `limits`。

## 可信度限制

- 這只是**已準備輸入的驗證**，不是模型推論，也不是原始資料轉換器。
- metadata 相符（例如 `preprocessing_id` 一致）**不能證明**該前處理真的被正確執行過。
- 雜湊值只能證明「bytes 相同」，**不能證明來源**。contract 本身是呼叫端信任的參考，本工具沒有簽章機制。
- 日期只是 legacy 標籤，本工具不能證明歷史上當時確實能取得這些資料。

## 測試

```bash
python -m unittest discover -s tools/model_input -p 'test_*.py' -v
```

測試全部使用合成資料：在執行時用 `tempfile`、`struct.pack` 和 `hashlib` 產生，「model」artifact 只是一段文字 bytes（不是真正的 pickle）。不需要網路、資料庫或任何第三方套件。

本機實際候選資料包的來源、前處理品質與驗收（本機紀錄）另外記錄。矩陣與原始快取保留在未追蹤的 `.local/`；此目錄只放工具，不包含實際資料檔。
