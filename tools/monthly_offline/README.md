# monthly-offline：離線月度排名訊號重建工具

用一個入口重建：

```
凍結的特徵 Parquet → legacy 前處理（legacy_gate89）→ 已驗證的 JSON 模型預測 → 月度排名訊號
```

**不在範圍內**：交易、下單執行、回測、PIT（point-in-time）驗證、模型訓練。
不用網路、不用 Git、不用資料庫、不載入 pickle、沒有替代（fallback）前處理。

> Claude Code 實作，Codex 審查與驗收。固定容器的 62 項測試已通過；真實資料兩次執行的 5 個輸出檔逐位元一致。另以獨立 NumPy／Booster 程式驗證矩陣、預測與 12 個月排名／選股。詳見驗收證據（本機紀錄）。

## 交付檔案

| 檔案 | 說明 |
|---|---|
| `monthly.py` | 主程式（在容器內執行）。原封不動地重用 `variants.py`、`replay.py` 的 API |
| `test_monthly.py` | `monthly.py` 的 unittest（需要 numpy/pandas/pyarrow，在固定容器內執行） |
| `../../containers/monthly-offline/run.py` | 已整合的主機端啟動器，只用標準函式庫 |
| `../../containers/monthly-offline/test_launcher.py` | 啟動器的 unittest（只用標準函式庫，docker 用 mock，不會真的啟動） |
| `README.md` | 本文件 |

唯讀參考檔（**沒有修改**）：`variants.py`、`replay.py`、`contract.json`。

## monthly.py

```
python monthly.py --manifest PATH --expected-manifest-sha256 HEX --output NEW_DIR
```

- 成功時 exit 0，stdout 印一行 JSON（`status`、`summary_sha256`、月份統計）。
- 任何錯誤都 exit 2，訊息寫到 stderr（`FAILED (...)`），**不會產生完成標記 `summary.json`**。
- `--output` 必須是還不存在的路徑（已存在的目錄、壞掉的 symlink 都會在做任何工作前被拒絕）；父目錄必須已經存在。

### Manifest（`monthly-offline-input/1`）

```json
{
  "schema": "monthly-offline-input/1",
  "files": {
    "contract":  {"path": "contract.json",  "sha256": "<64 位小寫 hex>"},
    "package":   {"path": "package.json",   "sha256": "..."},
    "reference": {"path": "reference.json", "sha256": "..."},
    "model":     {"path": "model.json",     "sha256": "..."},
    "source":    {"path": "source.parquet", "sha256": "..."}
  }
}
```

- 最上層的鍵必須剛好是 `schema`、`files`；`files` 必須剛好是這五個角色；每個項目必須剛好有 `path`、`sha256`。
- `path` 必須**完全等於**上表的檔名（不接受 `./`、`../`、絕對路徑或互換），以 manifest 所在目錄為基準解析，所以不會有路徑穿越。
- sha256 必須是 64 位小寫 hex。JSON 用 `variants.loads_strict` 解析，會拒絕重複鍵和 NaN/Infinity。
- 輸入檔不可以是 symlink（`O_NOFOLLOW`），而且必須是一般檔案。

### 處理順序（fail closed）

1. 檢查輸出路徑不存在。
2. manifest 只讀一次 → 先比對 `--expected-manifest-sha256` → 之後才做嚴格 JSON 解析和 schema 驗證。
3. 五個輸入檔各讀**一次**成 bytes，**全部** hash 驗證完才開始任何解析、Parquet 解碼或模型載入。
4. contract：`temporal_mode` 只接受 `legacy_replay`。
   - `market` / `system`：立刻以 `unavailable_feature_lineage` 失敗，發生在模型載入和任何輸出之前。原因是需要每個特徵的歷史修訂可得性（per-feature historical revision availability），一般的營收公布 fixture 不夠。
   - 其他未知或近似的模式也會失敗。
   - 其餘欄位必須跟內建的 `EXPECTED_CONTRACT` 完全一致，型別也要一致（例如 `[False, 166]`、`166.0` 都會被拒絕）。多出來的鍵（例如 `pit_verified: true`）也會被拒絕，所以 v1 **不能**靠宣告旗標來開啟 strict/PIT 模式。
5. package：`variants.parse_package`，另外要求 `preprocessing_id == "v3-exp-ratio-f64-gate89-model49-v1"`。
6. reference：`variants.parse_reference(ref, info, package_sha256)`，必須是 `real-model-replay/1`、`status: ok`、`mode: pickle` 的報告。另外檢查：
   - package `artifacts.feature_cache_parquet` 等於 manifest 的 source hash；
   - reference `hashes.exported_json` 等於 manifest 的 model hash；
   - iteration_range 等於 contract。
7. runtime 預檢：`variants.runtime_versions()` 的 python/numpy/pandas/pyarrow/xgboost/sklearn 必須**完全等於** contract `runtime`，而且 `OMP_NUM_THREADS`、`MKL_NUM_THREADS`、`OPENBLAS_NUM_THREADS` 都必須是 `"1"`。
   - 不要求舊 reference 的 runtime 等於現在的 runtime。
   - `platform` 不比對，但會原樣記錄在 summary。
8. `pd.read_parquet(io.BytesIO(已驗證的 bytes))` → 拒絕空資料 → `variants.validate_source`。
9. 覆蓋率 `compute_coverage`：
   - 列出所有不重複的來源日期（排序後）；
   - 每個 `YYYY-MM` 最多只能有 1 個不同的 `legacy_label_date`；
   - 每個日期記錄 `raw_rows`、`eligible_rows`（通過 gate89）、`excluded_rows`，以及每個 gate 欄位的缺值數。各欄位的缺值數會**重疊**，不能加總當成被排除的列數；
   - 某日期有 0 筆合格 → 保留在覆蓋率裡，狀態是 `no_signal_gate_empty`，不產生任何分數；
   - 某日期剛好 1 筆合格 → 拒絕（門檻是第二高分，至少需要 2 筆）。
10. 只重建 `legacy_gate89`（`variants.build_variant`），然後 `variants.verify_baseline` 比對 package/reference 的 row_keys、shape、matrix sha256。覆蓋率的合格 key 和每日筆數必須跟矩陣一致。以上都在模型載入之前完成。
11. `variants.load_model(已驗證的 model bytes, pkg, replay, xgb)`：從記憶體載入 JSON，不重新讀檔、不用 pickle；透過 `replay.prepare` 強制 CPU 單執行緒。之後再檢查實際生效的單執行緒控制和 166 rounds / `[0,166]`。
12. `variants.predict`（wrapper 重複預測加 Booster 交叉檢查）。原始 `<f4` bytes 必須跟 reference 的預測 bytes **完全一樣**。
13. `compute_rankings`：
    - 用模型預測算一次，再用 reference 預測獨立重算一次，兩者必須相同；
    - 另外跟 `replay.per_date` 交叉核對。實際讀過 replay.py，用到的欄位是 `date`、`rank_order`、`selected`（依股票代號排序）、`threshold`、`gap_2nd_3rd`。
14. 所有輸出先在記憶體裡序列化完 → 建立新目錄 → 用 `xb` 寫入 → 最後才發布 summary。

### 排名規則（`compute_rankings`，可以單獨測試）

- key 是 `[legacy_label_date, stock_id]`，不可重複；不需要預先排序，輸出一律依 (date, stock_id) 正規化。
- 分數必須是有限值、而且能精確用 float32 表示的浮點數。bool、int、NaN、Inf、非 float32 精確值都會被拒絕。
- 每個日期至少 2 筆。排序依分數由高到低，同分時依 `stock_id` 遞增（Python 字串順序）。
- `threshold` 是排名第 2 的分數（依正規化後的排名取值，因此 ±0 的結果是確定的）。所有 `score >= threshold` 的股票都入選，包含所有同分。
- 每月輸出 `legacy_label_date`、`ranked`（`[{stock_id, rank, score, selected}]`）、依排名順序的 `selected_stock_ids`、`threshold`，以及 `second_third_gap`（只有 2 筆時是 `null`；`-0.0` 會正規化成 `0.0`）。
- 標籤只用 `legacy_label_date`，**不是** decision_at 也不是 execution_date；工具不會發明任何訊號或交易時間戳。

### 輸出（`NEW_DIR`）

| 檔案 | 內容 |
|---|---|
| `matrix.bin` | 基準矩陣，`<f8`、C order |
| `predictions.bin` | 模型預測，`<f4` |
| `coverage.json` | 每日覆蓋率（`monthly-offline-coverage/1`） |
| `signals.json` | 每月訊號（`monthly-offline-signals/1`），每月的 `status` 是 `ranked` 或 `no_signal_gate_empty` |
| `summary.json` | **最後寫入的完成標記**（`monthly-offline-summary/1`，`status: "successful"`） |

summary 內容：
- 所有其他輸出的 sha256；
- manifest 與五個輸入的 hash（只放檔名，不放絕對路徑）；
- `monthly.py`、`variants.py`、`replay.py` 的程式碼 hash；
- contract 全文、有序的特徵清單、矩陣 shape、row_keys hash（緊湊 JSON 的 sha256）；
- 前處理設定、實際 runtime、實際生效的執行控制；
- 模型原始 pickle 與匯出 JSON 的 hash、reference 預測 hash；
- 各項檢查結果，以及限制說明：
  - `pit_verified: false`
  - `training_provenance_complete: false`（trial625 參數相符，但確切的來源資料、訓練前處理鏈不完整）
  - `execution_backtest_performed: false`

輸出不含時鐘或路徑相依的內容；同一台主機、同樣的輸入，產生的位元組相同。

寫入失敗時的行為：
- summary 先寫到排他建立的暫存檔 `.summary.json.partial`，所有寫入都成功後才用 `os.rename` 原子地改名成 `summary.json`；
- 任何寫入出錯都會刪除暫存 summary、exit 2；
- 已寫入的部分輸出會留在原地（不會自動刪除目錄），但**沒有** `summary.json`。

**完成檢查：確認 `summary.json` 的 `status == "successful"`，並重新核對其列出的輸出雜湊。** 完成標記不代表收益、PIT 或訓練來源已驗證。

## 容器入口（主機啟動器）

安裝配置（`repo root = parents[2]`）：

```
<repo>/containers/monthly-offline/run.py          ← 已整合入口
<repo>/tools/monthly_offline/monthly.py
<repo>/tools/preprocessing_variants/variants.py
<repo>/tools/model_replay/replay.py
```

```
python3 containers/monthly-offline/run.py --bundle DIR --expected-manifest-sha256 HEX --output NEW_DIR [--dry-run]
```

- 只用標準函式庫（不 import numpy/variants）。在呼叫 docker **之前**，用跟 monthly.py 相同的嚴格規則讀取並驗證 `DIR/manifest.json` 和五個輸入（schema、路徑、hash、重複鍵）。
- 只用 bind mount 唯讀掛載個別檔案：
  - manifest → `/inputs/manifest.json`
  - 五個輸入 → `/inputs/<檔名>`
  - `monthly.py` → `/tool/monthly.py`
  - `variants.py` → `/variants/variants.py`
  - `replay.py` → `/replay/replay.py`
- **不會**掛載整個 bundle 目錄，也不會複製 `.env`；不掛載任何憑證、`/etc`、docker socket。
- 輸出：`NEW_DIR` 的父目錄必須已經存在，以讀寫方式掛載到 `/out`；monthly.py 收到的是 `--output /out/<basename>`。啟動器本身**不會** mkdir。
- 拒絕的情況：
  - 輸出已存在或是壞掉的 symlink；
  - 路徑中有 symlink（bundle、輸出父目錄、工具目錄）；
  - 輸入檔本身是 symlink；
  - 輸出父目錄包含輸入或工具檔，或位在 bundle/工具目錄內；
  - 主機路徑中有逗號、引號、控制字元（避免 `--mount` 解析問題）；
  - basename 不符合 `[A-Za-z0-9][A-Za-z0-9._-]*`；
  - uid 或 gid 為 0。
- docker 參數：`--pull never --platform linux/amd64 --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,size=128m --cap-drop ALL --security-opt no-new-privileges --user <uid>:<gid> --memory 2g --cpus 1 --pids-limit 64 --entrypoint python`，以及環境變數 `OMP/MKL/OPENBLAS_NUM_THREADS=1`、`PYTHONDONTWRITEBYTECODE=1`、`MPLCONFIGDIR=/tmp/matplotlib`、`PYTHONPATH=/tool:/variants:/replay`。另外加了 `--rm`，只移除容器，不影響輸出。
- 用 `subprocess.run(argv 清單)` 呼叫，不經過 shell；回傳 docker 的原始 exit code。docker 無法啟動時回傳 2。
- `--dry-run`：只印出 JSON（image、hash、argv），不呼叫 docker、不建立目錄、不用網路。
- 映像檔是固定的**本機** image ID，搭配 `--pull never` 使用，**不代表**可以從 registry 下載；重建映像檔的步驟不在本次範圍內。

已核對並實際執行的映像 ID：`sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b`。Codex 修正 Claude 初稿中截短的 ID，沒有替換為可變標籤。

已知限制：
- 主機驗證 hash 和 docker 掛載之間有 TOCTOU 時間差，但容器內的 monthly.py 會再驗證一次全部 hash，所以被竄改的輸入仍然會 fail closed。
- `/out` 父目錄在容器內可以寫入，建議使用專用的空父目錄。

## 測試方法

在儲存庫根目錄執行。主機需有 Docker 及上述已存在的固定映像；不會自動下載或安裝套件。

```bash
docker run --rm --pull never --platform linux/amd64 --network none --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,size=128m --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" --memory 2g --cpus 1 --pids-limit 64 \
  --env OMP_NUM_THREADS=1 --env MKL_NUM_THREADS=1 --env OPENBLAS_NUM_THREADS=1 \
  --env PYTHONDONTWRITEBYTECODE=1 --env MPLCONFIGDIR=/tmp/matplotlib \
  --env PYTHONPATH=/tool:/variants:/replay:/launcher \
  --mount "type=bind,source=$PWD/tools/monthly_offline,target=/tool,readonly" \
  --mount "type=bind,source=$PWD/tools/preprocessing_variants,target=/variants,readonly" \
  --mount "type=bind,source=$PWD/tools/model_replay,target=/replay,readonly" \
  --mount "type=bind,source=$PWD/containers/monthly-offline,target=/launcher,readonly" \
  --entrypoint python sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b \
  -m unittest -v test_monthly test_launcher
```

共 62 項（45 項主流程、17 項啟動器）已通過。只跑主機端測試：

```bash
python3 -m unittest discover -s containers/monthly-offline -p 'test_launcher.py' -v
```

測試涵蓋範圍：
- **hash 順序**：manifest 在解析前先驗 hash；輸入 hash 不符時，在任何解析、解碼、模型載入之前就失敗（用 mock 計算呼叫次數）。
- **嚴格格式**：manifest 和 contract 的 schema、路徑、重複鍵；preprocessing_id；PIT 模式（market/system）在模型載入和輸出之前失敗；未知或近似模式；bool 當 int。
- **runtime**：版本漂移、執行緒環境變數。
- **分數與排名**：重複或未排序的 key；NaN、Inf、bool、int、非 float32 精確值；三方同分（含 ±0）；只有 1 筆合格的日期被拒絕；0 筆合格的日期保留在覆蓋率裡；同一個月出現兩個日期；來源列順序不影響結果。
- **fail closed**：矩陣不符、預測不符、CPU 控制沒有生效時失敗；已存在或壞掉 symlink 的輸出被拒絕；部分寫入或改名失敗時沒有完成標記；輸入不會被修改；重複執行的輸出位元組相同。
- **啟動器**：dry-run、不經過 shell、固定 image、窄範圍掛載、不覆寫、逗號、symlink、重疊路徑、manifest 竄改、root、安裝配置。

合成測試不會訓練或載入真的模型：`variants.load_model`、`variants.predict`、runtime 都用 mock；其他部分（`variants`/`replay` 的驗證、`build_variant`、`verify_baseline`、Parquet 讀寫、排名）都是真的執行。
