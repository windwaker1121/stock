# XGBoost 數值重現工具（合成 fixture）

本機交付：Claude Code 實作，Codex 審查、補上固定模型跨版本推論並完成容器驗證。測試結果見 驗證紀錄（本機紀錄）。

這套工具只檢查版本相容性和數值重現，不是交易策略。它在既有映像中用合成資料訓練小型 XGBoost CPU 模型，產生證據 JSON，再比較兩份報告的數值和選股決策。工具不讀取 DB、原模型 pickle、原始資料或網路，也不計算收益，因為這裡沒有真實報酬資料。

## 檔案

| 檔案 | 用途 |
| --- | --- |
| `probe.py` | 在映像內執行（需要 numpy、pandas、xgboost），輸出 `--output` 報告和兩份 JSON 模型 |
| `compare.py` | 比較 baseline 與 candidate 報告，只用 stdlib，`--atol`、`--rtol` 必須明確指定 |
| `reference_inference.py` | 用候選環境載入 baseline 的合成 JSON 模型，只推論、不重訓；先核對模型雜湊 |
| `compose.yaml` | `baseline`、`candidate`、`reference` 三個一次性服務，以映像 ID 鎖定、隔離執行 |
| `tests/test_compare.py` | stdlib unittest，透過 CLI 的 exit code 驗證 compare 的失敗行為 |

## 三種重現，不可混為一談

1. **版本重現**：映像內實際的 Python、架構和套件版本，以及 import 成功與否。probe 會記錄 `environment`、`imports`、`xgboost_meta`（含 `build_info`，舊版沒有就記為 `null`）。optuna、scipy、sklearn、talib 等選用套件在核心檢查之後才 import，失敗只會記錄下來，不影響 XGB 檢查。
2. **訓練重現**：同一環境以相同參數訓練兩次（`retrain_twice`）。跨環境時，compare 會比較兩邊重新訓練出的預測。
3. **推論／決策重現**：同一個模型重複推論（`repeat_inference_same_model`）、JSON 存讀前後（`save_load_roundtrip_*`）、pandas 路徑（`pandas_dataframe_path`），以及跨環境的 Top2 與門檻選股結果。

同環境的檢查一律要求 float32 位元完全相同。模型 JSON 的 bytes hash 只作參考，因為跨版本可能有 metadata 差異。數值是否一致一律以預測值判定。

## Fixture 與訓練契約

- 10 期 × 8 檔，股票代號是合成的 `X01`–`X08`。前 6 期作訓練，後 4 期作測試，共 32 筆預測。每筆預測都有 `key`、`date`、`stock_id`。
- 特徵值都是 k/8，標籤都是 k/64，以整數運算產生，float32 可以精確表示。資料固定為 `<f4`、C-order、期別優先排列，欄位順序固定為 `feat_0..feat_5`。
- 報告會記錄特徵、標籤、sample key、測試 key 的 sha256，以及 shape、dtype、feature_names。
- 會明確檢查 NaN/inf、重複鍵和特徵契約，並做負向自測，確認驗證器會拒絕刻意破壞的輸入。另外也確認 xgboost 會拒絕欄序錯置的 DMatrix。
- 訓練使用 `xgb.train`、`tree_method=hist`、`objective=reg:squarederror`、`nthread=1`，並固定 seed、max_bin、max_depth、min_child_weight、gamma、eta、subsample=1、colsample_bytree=1、base_score、reg_lambda、reg_alpha、num_boost_round。完整參數見 `probe.py` 的 `TRAIN_PARAMS`。

## 操作步驟

1. **確認映像存在且 ID 正確**（compose 設定 `pull_policy: never`，不會自動拉取或升級）：
   ```sh
   docker image inspect --format '{{.Id}} {{.Architecture}}' \
     sha256:664d9769e75d3f2d19ea8ee6fd5dbf6f7b8679441b9719f03635d25c93db53d9 \
     sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b
   ```
   不要刪除或覆寫這兩個映像。若要用 `BASELINE_IMAGE`、`CANDIDATE_IMAGE` 覆蓋，只能填 `sha256:` ID 或 `repo@sha256:` digest，不能用可變的 tag。
2. **事先建立輸出目錄並設定權限**。容器以非 root 身分執行，根檔案系統唯讀，持久輸出僅 `/out` 可寫，另有容器結束即消失的 `/tmp` tmpfs。compose 設定 `create_host_path: false`，所以目錄必須先存在，且屬於執行 UID：
   ```sh
   mkdir -m 700 /path/to/probe-out          # 空目錄，不要放其他資料
   export PROBE_OUT_DIR=/path/to/probe-out PROBE_UID=$(id -u) PROBE_GID=$(id -g)
   ```
   `PROBE_UID` 不可為 0。probe 不會覆寫既有檔案（exit 2），所以每輪都要用新的空目錄。
3. **檢查設定後依序執行**（在本工具目錄下）：
   ```sh
   docker compose config            # 確認 image ID、掛載、限制
   docker compose run --rm baseline
   docker compose run --rm candidate
   docker compose run --rm reference  # 必須在 baseline 完成後；只重放固定模型
   ```
   執行中可以用 `docker inspect --format '{{.Image}}' <container>` 核對容器用的是不是預期的映像 ID。
   compose 的設定：`network_mode: none`、`read_only`、`cap_drop: ALL`、`no-new-privileges`、`pids_limit`、記憶體上限、`cpuset: "0"`、OMP/MKL/OPENBLAS/NUMEXPR 執行緒都設為 1、`PYTHONHASHSEED=0`，並隱藏 GPU。容器只唯讀掛載本工具目錄，加上可寫的輸出目錄。
   映像內的直譯器假定叫 `python`；若不是，請調整 `entrypoint`。本機 Docker Compose v5.3.1 已驗證可接受 `sha256:` ID；換機時仍須先確認映像存在，不要改用可變 tag 取代。
4. **比較**（主機上以 Python 3.7+ 執行，不需第三方套件）：
   ```sh
   # 嚴格：0 容忍
   python3 compare.py --baseline "$PROBE_OUT_DIR/baseline.json" --candidate "$PROBE_OUT_DIR/candidate.json" \
     --atol 0 --rtol 0 --output /path/to/compare-strict.json
   # 手動容差：需記錄理由，且決策變化仍會失敗
   python3 compare.py --baseline "$PROBE_OUT_DIR/baseline.json" --candidate "$PROBE_OUT_DIR/candidate.json" \
     --atol 1e-6 --rtol 0 --output /path/to/compare-tol.json
   # 固定同一模型在候選版本的推論，與跨版本重訓分開判讀
   python3 compare.py --baseline "$PROBE_OUT_DIR/baseline.json" --candidate "$PROBE_OUT_DIR/reference.json" \
     --atol 0 --rtol 0 --output /path/to/compare-reference.json
   ```
5. **測試 compare**：`python3 -m unittest discover -s tests -v`

## 退出碼

| 工具 | 0 | 1 | 2 |
| --- | --- | --- | --- |
| probe | 全部檢查通過 | 有檢查失敗，原因寫在報告的 `reasons` | 參數或輸出路徑問題 |
| compare | 通過 | 數值超出容差，或決策改變 | 輸入無效或契約不符（fail closed） |

## compare 判定規則

- **fail closed（exit 2）**：以下任一情況都會拒絕，不計算數值：
  - 報告 `status` 不是 `ok`，或 schema 不符。
  - fixture hash、dtype、shape、feature 順序、訓練參數、num_boost_round 不一致。
  - 缺欄位、缺 key、重複 key（包含 JSON 物件鍵重複）。
  - 出現 NaN/Infinity 或溢位數值，或 pred 不是數字。
  - sample key 順序不同，或順序與 `test_keys_sha256` 不符；每期列不連續，或某期少於 3 檔。
- **數值**：輸出 max absolute error、RMSE，以及 `abs(c-b) > atol + rtol*abs(b)` 的樣本數。超出任何一筆就 exit 1。
- **決策**（任一期改變就 exit 1，即使容差很寬也一樣）：
  - 固定 Top2：依分數由高到低排序，同分時依 `stock_id` 字串升冪排序，取前 2。**這與現行策略不同**，只作為穩定的參考名單。
  - 門檻選股：模擬現行做法，選出分數 `>=` 當期第二高分的所有股票。遇到同分時可能超過 2 檔，報告會列出檔數。
  - 每期輸出名單、新增與移出的股票、第 2 名與第 3 名的分差，以及邊界風險。邊界風險的定義是分差 `<= tol(2nd)+tol(3rd)`；嚴格模式下只有同分時才會標記。邊界風險只作提示，不會單獨造成失敗。

## 限制與後續

- 本輪只使用合成 fixture，**不代表真實策略**。通過也不保證真實資料、真實模型或持股結果一致。
- 只測 CPU，**不保證 CPU/GPU 一致**，也不測 CUDA。
- 不自動升級套件，不讀原 pickle，不重建映像。
- 兩個最終映像的核心及選用套件已通過本機 import 檢查；這不代表 Optuna 儲存後端、完整爬蟲或原策略 API 都已驗證。
- 同一個映像名稱不等於可從原始碼重現建置。目前做法是保留既有映像並鎖定 ID，這只是凍結的第一步。以下仍待後續：
  - 乾淨重建的 lockfile 與重建驗證。
  - 原模型的來源版本、資料及 trial 證據。
- 取得可信模型後，應先在**原版本映像內隔離**載入，以 `save_model` 轉存為 JSON。之後再用真實固定資料（固定 dtype、欄序、sample key）以同樣流程驗收：推論重現、決策重現、跨版本比較。

XGBoost 官方區分穩定模型格式與不保證跨版本相容的 pickle 記憶體快照；原模型遷移應依此分開處理。[Model IO 文件](https://xgboost.readthedocs.io/en/release_1.6.0/tutorials/saving_model.html)
