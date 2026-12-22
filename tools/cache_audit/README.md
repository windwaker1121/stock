# 離線 DataFrame 快取等價性與缺值稽核（cache_audit）

本工具在**完全離線**的情況下做兩件事：

1. 比較「凍結的原始 DataFrame pickle（在隔離的舊執行環境中載入）」與「對應的 Parquet（在新執行環境中載入）」是否等價。比對範圍包含所有欄／列標籤及其順序，以及 float64 的原始位元組。
2. 分開診斷 gate 篩選造成的缺值排除，以及舊版指數轉換 `(exp(x)-exp(-x))/(exp(x)+exp(-x))` 的溢位問題。

**不支援、也不需要模型 pickle**。工具不會匯入 xgboost、資料庫、網路、模型或策略相關程式碼。

## 檔案

| 檔案 | 說明 |
|---|---|
| `cache_audit.py` | 核心函式與 CLI |
| `test_cache_audit.py` | pytest 測試（全部使用 tmp 目錄內的合成資料） |
| `README.md` | 本文件 |

## 相容環境

- Python 3.7 / NumPy 1.19.5 / pandas 0.24.2（舊環境：匯出 pickle）
- Python 3.11 / NumPy 1.26.4 / pandas 2.2.3（新環境：匯出 Parquet、比對、診斷）

程式刻意避開舊版沒有的 API，例如 `dropna(ignore_index=)`、`to_numpy(dtype=)`、`groupby(dropna=)`、`np.array_equal(equal_nan=)`。只有新環境中的 `pd.read_parquet` 需要 pyarrow，舊環境不必安裝。

## 流程

```bash
# 舊環境（隔離容器內），僅限已釘選雜湊、可信任的 DataFrame pickle
python3 cache_audit.py export --input frame.pkl --format pickle \
    --expected-sha256 <HASH> --output snap_old --allow-trusted-data-pickle

# 新環境
python3 cache_audit.py export --input frame.parquet --format parquet \
    --expected-sha256 <HASH> --output snap_new
python3 cache_audit.py compare --left snap_old --right snap_new      # 0=equal, 2=different/錯誤
python3 cache_audit.py diagnose --input frame.parquet --expected-sha256 <HASH> \
    --contract contract.json --output diag.json
```

所有子命令都會在 stdout 輸出 JSON。輸入無效或發生 IO 錯誤時，輸出 `{"status":"error","error":...}` 並以 exit code 2 結束，不會印出 traceback。工具不掃描目錄、不改寫原始檔，所有輸出都拒絕覆寫既有路徑。

## 快照格式（format_version 1）

`export_frame(frame, output_directory)` 只接受符合以下條件的 `pandas.DataFrame`：

- 所有資料欄都是 NumPy `float64`（float32／int／object 會直接拒絕，不做有損轉換）
- 欄標籤唯一、列標籤唯一
- 不含空值標籤
- 非空

它會建立**新的**目錄（目錄已存在就拒絕），寫入兩個檔案：

- `values.bin`：little-endian、row-major 的 float64 原始位元組，保留 NaN payload、±Inf 與 -0.0。匯出時不排序、不重排。
- `meta.json` 包含以下欄位：
  - `format_version`、`shape`、`column_dtypes`
  - `index` / `columns` 兩個軸描述，各含：
    - `structure`：`Index` 或 `MultiIndex`，不記錄會隨版本改變的內部模組路徑
    - `nlevels`
    - `names`
    - `level_dtypes`：取自 `get_level_values(i).dtype`，不受未使用 levels 影響
    - `labels`：依原順序列出的完整標籤
  - `values_sha256`
  - `metadata_sha256`
  - `info`：僅供參考，記錄來源格式、輸入雜湊與各套件版本，**不納入等價比較**

標籤以「帶型別的 JSON」編碼，避免 `1`、`"1"`、`1.0` 被混為一談：

| 型別 | 編碼 |
|---|---|
| str | `{"t":"str","v":...}` |
| int / numpy integer | `{"t":"int","v":...}` |
| 有限 float | `{"t":"float","v":"<float.hex>"}` |
| naive `pd.Timestamp` | `{"t":"timestamp_ns","v":<奈秒整數>}` |
| 名稱為 None | `{"t":"none"}`（只允許用於 names） |

MultiIndex 的每個標籤是一個逐 level 的串列。時區感知的 Timestamp、bool、NaN／NaT 及其他型別一律拒絕。日期值以整數奈秒儲存，不受顯示格式影響；原始 `datetime64[ns]`／`datetime64[ms]` 的 dtype 差異仍會使嚴格快照比較失敗，不能自行略過。

> `metadata_sha256` 只能偵測意外毀損或未同步重算雜湊的修改，**不是**防偽簽章。

## compare 報告的解讀

`compare_snapshots` 會先驗證兩邊的資料，任何一項失敗都會拋出 `AuditError`，不會被當成一般的「不同」結果：

- metadata schema 與 `metadata_sha256`
- 宣告的 shape 與標籤數量
- `values.bin` 長度必須等於 `rows*cols*8`
- `values_sha256`

比對過程不會做任何 pickle 反序列化。

| 欄位 | 意義 |
|---|---|
| `metadata_equal` | shape、dtypes、兩軸的 structure/nlevels/names/level_dtypes/labels（含順序）完全相同 |
| `numeric_equal` | 逐格相等；同位置 NaN 視為相等，`-0.0 == 0.0` |
| `raw_bits_equal` | 位元組完全相同 |
| `nan_mask_equal` | NaN 位置相同 |
| `differing_numeric_cells` | 數值不等的格數 |
| `differing_non_nan_bits` | 至少一側非 NaN 且位元不同的格數（包含正負零） |
| `differing_nan_payload_cells` | 兩側皆為 NaN 但 payload 不同的格數 |
| `exact_bits_ready` | `metadata_equal` 且 `raw_bits_equal` |
| `differences` | 欄位差異明細；標籤差異會標示 `order_only` 或 `labels_differ` |

**`status: "equal"` 的意思是 metadata 相等加上數值相等，不代表位元組相同**。需要逐位元一致時，請檢查 `exact_bits_ready`。數值以**位置**比對，不做對齊，所以只要標籤順序、名稱或 dtype 不同，即使位元組相同也一定回報 `different`。

## diagnose

`diagnose_frame(frame, feature_names, gate_features)` 的前提如下：

- `index.names == ['stock_id','date']`，且 date 為 naive datetime64
- 欄位全為 float64、標籤唯一
- 兩份清單都是有序、不重複的字串清單
- `feature_names ⊆ gate_features`，而且所有欄位都存在於 frame 中

CLI 只接受 Parquet（會檢查 `PAR1` 魔術位元組）；contract 中的其他鍵會被忽略。

計算方式：

- `gate_keep`：所有 gate 欄都不是 NaN 的列
- `model_keep`：所有模型欄都不是 NaN 的列

兩者都比照舊版 `dropna`，Inf 不算 NaN。

**列層級統計**

- `rows`：`raw`、`gate_kept`、`model_only_kept`、`extra_excluded`（模型欄完整但被 gate 排除）
- `per_date`：依日期排序的上述計數
- `first_surviving_date`

**欄層級統計（`gate_columns`）**

- `raw_missing`、`raw_inf`
- `missing_on_extra_excluded_rows`、`missing_on_gate_excluded_rows`：各欄的計數會重疊，不可相加
- `available_before_first_surviving_date`、`first_available_date`：用來辨識 warmup 期間

**`legacy_transform`**

只對 gate 保留下來的列、模型欄進行計算，在 `errstate` 忽略警告的情況下用 float64 計算舊公式。aggregate 與每個特徵都會回報：

- 舊公式：`before_inf`、`after_nan`、`after_inf`、`finite_input_to_nan`、`affected_rows`、`rows_with_nan`
- 與 `np.tanh` 比較：`stable_after_nan`、`stable_after_inf`、`finite_value_differences`、`max_abs_finite_difference`、`legacy_nan_converted_to_finite`
- 假設把舊公式的 NaN 填成 -1.1：`fill_minus_1_1_changed_cells`、`fill_minus_1_1_changed_rows`

以上**純屬診斷**：不修改輸入、不填補實際值、不寫出新的策略資料。輸出只包含有限數值與 Python 原生 int/float；沒有可比較的值時以 `null` 表示。

## 安全說明

- 每次載入資料前，都會先把整個檔案讀進記憶體並驗證 sha256，之後才反序列化**同一份位元組**，避免驗證後檔案被替換（TOCTOU）。
- pickle 必須同時提供 `--allow-trusted-data-pickle` 與正確的雜湊才會載入，而且只能用於父流程在隔離容器中提供的可信 DataFrame。旗標與雜湊**只是授權與完整性檢查，不是安全保證**；pickle 本質上可以執行任意程式碼，隔離必須由呼叫端負責。
- 本工具僅授權用於可信的 DataFrame pickle。它不能在反序列化前判定 pickle 是否包含模型或其他可執行內容；呼叫端不得提供模型 pickle。本輪驗證容器只掛載兩份已固定的 DataFrame 快取。

## 測試

```bash
python3 -m pytest -q test_cache_audit.py
```

測試全部在 pytest 的 tmp 目錄中自行建立合成資料，不讀取真實檔案、不下載任何東西。Parquet 相關測試在沒有 pyarrow 時會自動 skip。Codex 已於固定映像驗收：舊環境 36 項通過、1 項因缺少 PyArrow 跳過；新環境 37 項通過。pytest 7.4.4 與相容依賴另行唯讀掛載，沒有安裝進既有映像；執行時加上 `-p no:cacheprovider` 避免寫入工具目錄。

實際特徵 pickle 有 26 欄 `object`，且其中所有值皆為 Python float；因此不能直接通過本工具的嚴格 float64 匯出。實際審查先保存原始 dtype 與值型別，再明確套用 V3 的 `astype(float64)`，分開報告原始型別與正規化後數值等價。工具本身不默默轉型。
