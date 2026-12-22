# 薄層全重建 CLI 與固定容器啟動器

> **本機驗收完成。** 固定容器內 26 項測試、主機純標準函式庫 5 項測試及 7 組真實 CLI 拒絕案例均通過。兩次原始 CSV 全流程的 10 個輸出檔逐位元相同，完整特徵與模型輸出符合獨立參考。詳見驗收證據（本機紀錄）。

## 範圍

`pipeline.py` 只做一件事：把**固定快照**的原始 CSV 依已驗收的模組串起來，並逐段核對雜湊：

```
prices.csv + revenues.csv + context + catalog
  -> full_features.rebuild（115 欄，全部由原始 CSV 計算，不讀任何舊 feature cache）
  -> variants.build_variant(legacy_gate89)（49 欄模型矩陣）
  -> 已驗證 JSON 模型 -> variants.predict（重複預測 / Booster 交叉檢查）
  -> monthly.compute_rankings / cross_check_replay / build_signals
```

這個工具**不是**完整策略，也不是 PIT 回測或交易回測。它不做訓練、交易、執行模擬、DB、網路。
只支援 `temporal_mode='legacy_replay'`，`market`/`system`/PIT 一律拒絕，claims 旗標也無法啟用。
特徵公式、模型、排名規則都沿用 dependencies 原樣，本層沒有重寫，也沒有做新的泛用框架。

## 交付檔與安裝佈局

| 交付檔 | 安裝位置 |
|---|---|
| `pipeline.py` | `tools/full_rebuild/pipeline.py` |
| `test_pipeline.py` | `tools/full_rebuild/test_pipeline.py` |
| `run.py` | `containers/full-rebuild/run.py` |
| `test_launcher.py` | `containers/full-rebuild/test_launcher.py` |
| `README.md` | `tools/full_rebuild/README.md`（建議） |

依賴模組採固定相對佈局（`dependencies/` 內容不修改，直接安裝到下列位置）：
`tools/full_features/full_features.py`、`tools/monthly_offline/monthly.py`、
`tools/preprocessing_variants/variants.py`、`tools/model_replay/replay.py`。

容器內對應路徑是 `/app/tools/<同上>`。CLI 不接受任意 module path。pipeline 先驗證 5 個工具檔的 sha256，
再用 `exec(compile(已驗證的 bytes))` 依序匯入 replay → variants → full_features → monthly，
並註冊為同名 `sys.modules`（因為 monthly 會 `import replay, variants`）。匯入時不會重讀磁碟檔，所以沒有 TOCTOU 問題，也不會寫 pyc。
`pipeline.py` 頂層只 import 標準函式庫；numpy、pandas、xgboost 都在所有雜湊驗證通過後才載入。

## 用法

```
python tools/full_rebuild/pipeline.py --manifest /bundle/manifest.json \
    --expected-manifest-sha256 HEX --output /outputs/new

python containers/full-rebuild/run.py --bundle ABS --expected-manifest-sha256 HEX \
    --output ABS/new [--dry-run]
```

錯誤時 exit 2，stderr 只印一行 `FAILED (fail-closed): 類型: 訊息`（截斷到 300 字元），不印 traceback 或輸入資料。
只攔 `Exception`；`KeyboardInterrupt`/`SystemExit` 不會被吞掉。

## manifest（`full-rebuild-input/1`）

頂層只能有 `schema`、`files`、`tools` 三個鍵。`files` 必須剛好 8 個 role，每個是 `{"path": 固定 basename, "sha256": 64 位小寫 hex}`：
prices→`prices.csv`、revenues→`revenues.csv`、context→`context.json`、catalog→`catalog.json`、
package→`package.json`、reference→`reference.json`、model→`model.json`、contract→`contract.json`。
`tools` 必須剛好是 `full_features.py`、`monthly.py`、`variants.py`、`replay.py`、`pipeline.py` → sha256。
未知 role、路徑穿越、非固定檔名一律拒絕。輸入檔放在 manifest 所在目錄。

讀檔使用 `os.open(O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC)`，再用 `fstat` 確認是 regular file，所以 symlink 和 FIFO 都會被拒，而且不會卡住。
每個檔案只讀一次成 bytes，單檔上限 4 GiB。CSV 用 `BytesIO` 解析，不另外依路徑重讀。

## 執行順序（fail closed）

1. 檢查 output 不存在（含斷掉的 symlink）、parent 已存在且不是 symlink。驗 manifest sha256 後才做 strict JSON 解析（重複鍵、NaN、Infinity、溢位 float 都拒絕）。接著驗 8 個輸入的 hash，再驗 5 個工具的 hash，最後才匯入工具。**任何雜湊失敗都不會建立 output，也不會載入模型。**
2. 解析 contract、package（`monthly.parse_package_strict`）、reference（`variants.parse_reference(ref, info, package_sha)`）。檢查 `reference.hashes.exported_json == model sha`、iteration_range、`reference prediction bytes sha == contract.expected.predictions_sha256`、`expected.model_shape == package shape`。
3. catalog（`feature-lineage-catalog/1`）：`features` 必須剛好 115 個唯一 name；`model_features`/`gate_features` 必須和 package 的 49/89 list 完全相同（含順序）；`claims.cache_provenance_verified`/`point_in_time_verified` 必須是 `false`。`feature_values_rebuilt` 這類舊 metadata 一律忽略，不當成計算結果。family 和 talib 規格交給 `full_features.rebuild` 驗證。
4. runtime 預檢用 `monthly.check_runtime`：固定版本，且三個 thread env 都是 `"1"`。
5. CSV 解析：`read_csv(BytesIO, dtype={stock_id,date: category, 數值: float64}, float_precision='round_trip', na_values=['\N'])`，再把 stock_id 轉成 object（str），date 先轉為 `str` 再用 `to_datetime` 轉成 tz-naive `datetime64[ns]`。表頭必須逐字相同，順序不符或多欄就拒絕。不過濾、不排序；資料列多欄導致 pandas 推斷 index 時也拒絕。
6. 呼叫 `full_features.rebuild`，然後核對 report 的 schema/status、claims=false、`all_requested_features_computed`、feature_runtime（嚴格型別比對，bool 不能當 0）、所有 unstable period 都是 int 0、indicator factory 是真的 TA-Lib。矩陣要是 native float64 且 shape 等於 contract；names 順序等於 catalog；keys 唯一、與列數對齊，且依 date-major 加上 `selected_stocks` 給定順序；`<f8` C-order bytes 的 sha 要等於 `expected.features_sha256`。
7. 建 MultiIndex(stock_id, date) 的 DataFrame，接著跑 `variants.validate_source`、`monthly.compute_coverage`、`variants.build_variant(BASELINE)`、`monthly.reconcile_coverage`。shape、row keys（須等 package/reference，因為 reference 預測依此排序）和 `<f8` sha 都對照 **contract.expected**。這裡刻意**不**呼叫 `variants.verify_baseline`，因為它比對的是舊 package 的 matrix hash。
8. 上面全部通過後才 `variants.load_model` → `monthly.check_execution` → `variants.predict`。預測 bytes 必須等於 reference，也等於 contract hash。之後算 rankings（並和用 reference 預測重算的結果比對）、`cross_check_replay`、`build_signals`。coverage/signals 的 `variants.dumps_strict` bytes 也要等於 contract hash。
9. 全部序列化完成後才呼叫 `monthly.write_outputs` 建立新目錄：檔案用 `xb` 寫入，`summary.json` 最後經 rename 原子發布。寫入失敗時不會留下 summary 或 partial 標記。

### 舊 package hash 不是本輪來源

`package.json` 仍帶著舊 feature-cache parquet hash 與舊模型矩陣 hash。它們只用來綁定 package 和 reference（`parse_reference` 的既有規則），**從不**拿來接受新 CSV 推得的 feature 或模型矩陣。
新矩陣的接受 hash 只看 `contract.expected`。summary 的 `baseline_sources` 會列出舊 hash，並明說它們不是本輪來源。
`inference_contract` 是已驗收的推論子契約，它的 pipeline 名稱提到 feature cache，但本流程**不讀** cache。

## contract（`full-rebuild-contract/1`）

鍵必須剛好是 `schema, pipeline='frozen_raw_to_monthly_selection', temporal_mode='legacy_replay', inference_contract（完整 monthly.EXPECTED_CONTRACT）, feature_runtime（固定 6 值）, expected（7 鍵）, claims（3 鍵，全部是 bool false）`。
`expected.feature_shape=[R,115]`、`model_shape=[N,49]`，R、N 必須是正整數且不可是 bool。其餘 5 個 hash 是小寫 hex。
另外要求 feature_runtime 的 python/numpy/pandas 和 inference_contract.runtime 一致。

## 輸出（新目錄）

`features.f64.bin`、`feature_keys.json`、`feature_names.json`、`feature-report.json`、`matrix.bin`、`row_keys.json`、`predictions.bin`、`coverage.json`、`signals.json`、`summary.json`。
JSON 一律使用 `variants.dumps_strict` 的 canonical 格式。內容不含現在時間、絕對路徑或耗時；summary 的 runtime 刻意排除 `platform` 字串（含主機 kernel），好讓同快照可以重現。
summary（`full-rebuild-result/1`，status `validated_frozen_raw_rebuild`）包含 manifest/input/tool hashes、runtime、feature_runtime、shape、各 hash、coverage totals、claims 全 false、基準來源說明、`outputs` 檔名→sha（不含自己），以及 limitations：來源執行上下文仍是候選，完整訓練來源未重現、PIT 未驗證、不是交易回測、固定快照而非任意未來資料、沒有做乾淨環境或跨主機移轉驗證。

## 主機啟動器 `run.py`

只用標準函式庫，不在主機 import pipeline、numpy 或 pandas。它會：

- 驗 manifest 外部 hash，並套用相同的 strict schema。
- 驗 8 個輸入與 5 個工具（固定 repo 佈局）的 hash。
- 要求 bundle、工具目錄和 output parent 的路徑都沒有 symlink 元件，含逗號、引號或控制字元就拒絕。
- 要求 output basename 安全且不存在，不在 bundle 或 tools 樹內，parent 也不能包含任何輸入、工具或啟動器目錄。
- 拒絕以 uid/gid 0 執行。

docker 參數：`--rm --pull never --platform linux/amd64 --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,size=256m --cap-drop ALL --security-opt no-new-privileges --user uid:gid --memory 8g --cpus 2 --pids-limit 64`，env 是 `OMP/MKL/OPENBLAS_NUM_THREADS=1` 和 `PYTHONDONTWRITEBYTECODE=1`。
manifest 和 8 個輸入**逐檔** readonly bind 到 `/inputs/`，5 個程式逐檔 readonly bind 到 `/app/tools/...`。output parent 是**唯一**可寫的 mount（`/outputs`）。
entrypoint 是 `python /app/tools/full_rebuild/pipeline.py --manifest /inputs/manifest.json --expected-manifest-sha256 HEX --output /outputs/BASENAME`。
以 list 傳給 `subprocess.run`，不經 shell，並把容器的非 0 exit code 原樣傳回。
`--dry-run` 只印 JSON（含 argv），不呼叫 docker，也不建立 output。不讀 `.env`、不掛 docker socket、不下載或建構 image；本機缺 image 時 `--pull never` 會直接失敗。

**Image 聲明：** `sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b` 是**現有本機 image 的固定 ID**。它不是乾淨重建的產物，也不是可跨主機下載的 registry 參照。本輪已核對 image 存在並實際完成執行。

## 測試與驗收

共 **26** 個測試方法：`test_pipeline.py` 21 個，`test_launcher.py` 5 個。單元測試使用合成資料；另有真實 CSV 容器驗收。單元測試中：`full_features.rebuild` 用 stub 取代、`variants.load_model` 用 mock、xgboost 用假 DMatrix 加假模型，所以不需要真實模型、500MB CSV、TA-Lib 或 xgboost。
真正的 `variants.predict`、`replay.predict_checks`、coverage、ranking、signals 和 `write_outputs` 都會實際執行。

- `test_pipeline.py` 涵蓋：manifest 精確 schema（未知 role、路徑穿越、tools 鍵）、strict JSON、symlink/FIFO 拒絕、hash 先於 parse（manifest、輸入、工具，且不匯入、不建 output）、固定佈局與禁止 module path 選項、匯入只執行已驗證 bytes、既有 output（檔、目錄、斷 symlink、缺 parent）、CLI exit 2 加單行 stderr、BaseException 不吞、contract 和 catalog 的嚴格型別、CSV 原樣順序、`\N` 與 round_trip、欄位拒絕、feature 結果各種拒絕、端到端成功（115 值全部來自 rebuild、matrix.bin 由獨立 numpy 推導比對、沒有 cache role、canonical JSON、summary 不含絕對路徑）、舊 package hash 不被接受、5 種期望 hash 不符、預測不符、寫入失敗不留 summary。
- `test_launcher.py` 涵蓋：dry-run argv（逐檔 readonly、唯一 RW `/outputs`、安全旗標、entrypoint、不呼叫 docker）、hash 與 schema 失敗、路徑和 output 拒絕（symlink、逗號、bundle/tools 內、parent 包含受保護路徑、既有或斷 symlink、非固定佈局、uid 0）、docker list args 和 exit code 傳遞、image 格式與只用 stdlib。

執行方式（安裝後）：

```
cd tools/full_rebuild && python -m unittest -v test_pipeline
cd containers/full-rebuild && python -m unittest -v test_launcher
```

`test_pipeline.py` 依序從 `$FULL_REBUILD_DEPS_DIR`（四個 .py 的扁平目錄）、安裝佈局 `../full_features/` 等、`./dependencies/` 尋找依賴模組，並用 `pipeline.import_tools` 載入。
找不到依賴或缺 numpy/pandas 時，相關測試會 **skip 而不是 fail**。請確認實際執行數與 skip 數（本次 26 執行、0 skip）。

## 真實資料驗收補充

首輪真實 CSV 執行發現 pandas 對重複營收日期 category 的 `to_datetime` 可能保留 category 型別，導致重建器拒絕。已改為先 `astype(str)`，新增 180 列重複日期迴歸案例；獨立核對 454,510 個日期值完全未變。失敗執行未產生輸出，原始交付與修正前程式均保留在本機驗收資料。

固定快照重建 39,888×115 特徵，產生 12,098×49 模型矩陣與 12,098 筆預測。36 個月中前 24 個月沒有合格訊號，後 12 個月有排名。這些是既有候選規則的重現結果，不代表可交易績效。啟動器實際掛載 14 個唯讀檔案與唯一可寫輸出目錄，未掛載快取、資料庫或 `.env`。
