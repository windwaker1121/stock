# clean-runtime：乾淨 runtime 容器與 profile 啟動器

> **乾淨容器已實際建構，兩次完整數值驗收通過。** 主機 Python 3.13 與固定 Python 3.11 各 46 項測試通過，3 組實際 CLI 錯誤 profile 正確拒絕且未呼叫 Docker。完整 10 檔與前階段參考逐位元一致；重複執行與最終證據見驗收報告（本機紀錄）。

## 目的與範圍

- 用固定官方 base `python:3.11.16-slim-trixie@sha256:e41613d4…b41e` 加 18 個固定 wheel，建構一個乾淨的
  runtime image，用來執行已封存的 full-rebuild pipeline（115 欄 → gate89 → model49 → 固定 JSON XGB → 月頻訊號）。
- 封存的入口 `containers/full-rebuild/run.py`（sha256 `2b6436ce…a66b`）和各 sealed 模組都**不修改**。
- 只適用於：固定輸入快照、CPU、linux/amd64、本機。**不代表**交易用途、PIT 正確性、可重新訓練，
  也不代表跨主機、跨 CPU 或跨平台會得到相同結果。

## 檔案

| 檔案 | 用途 |
|---|---|
| `Dockerfile` | 兩階段建構，兩階段用同一個固定 base；builder 在 `/opt/venv` 離線安裝 wheel，final 只 `COPY --from=builder /opt/venv` |
| `.dockerignore` | allowlist：只放行 `Dockerfile`、`.dockerignore`、`requirements.lock`、`wheelhouse/*.whl` |
| `run.py` | 主機端 profile 啟動器（stdlib-only，可用 `python -B -S`），安裝位置 `containers/clean-runtime/run.py` |
| `test_run.py` | stdlib `unittest`，使用合成 bundle 並 mock `legacy.prepare`，不需要 Docker 或 numpy |

## 建構與固定來源

context 目錄只能包含 `Dockerfile`、`.dockerignore`、`requirements.lock`、`wheelhouse/*.whl`（Codex 事先完成 hash 驗證的 18 個 wheel）。

```
docker build --network none --pull=false --platform linux/amd64 --no-cache -t <local-tag> <context>
```

- 安裝指令：`/opt/venv/bin/python -m pip install --no-index --find-links=/wheels --require-hashes --only-binary=:all: --no-cache-dir -r /requirements.lock`，
  沒有 `--no-deps`。builder 階段和 final 階段都會執行 `pip check`。
- 不使用 apt，也不下載任何東西，沒有 `# syntax=` frontend，也沒有 base build-arg。
  final 階段固定 `OMP/MKL/OPENBLAS_NUM_THREADS=1`、`PYTHONDONTWRITEBYTECODE=1`、`PATH=/opt/venv/bin:$PATH`，預設 `USER 1000:1000`。
- wheelhouse 只出現在 builder 階段，不會留在 final image 的 layer 裡。
  final 階段另外檢查 `sys.prefix == /opt/venv`，以及 Python 版本是 3.11.16。

### 已驗證的建構條件

基礎映像已在 linux/amd64 下實際解析及執行，Python 3.11.16、glibc 2.41。18 個 wheel 共 697,143,553 bytes，檔案 hash 及 wheel tags 都已核對官方 PyPI；[requirements.lock](requirements.lock)固定版本與 hash，[wheel-manifest.json](wheel-manifest.json)記錄精確下載檔。建構上下文另行準備，只有明列的 Dockerfile、鎖定檔與 wheel，未放入 repo、資料、模型或 `.env`。

builder 與 final 的 `pip check` 均成功；新 image 的 XGBoost、NumPy、pandas、PyArrow、scikit-learn 與 TA-Lib 已實際 import。TA C 版本為 `0.6.4 (Oct 20 2025 20:23:51)`。venv 另包含由固定基底提供的 pip 24.0／setuptools 79.0.1，總計 20 個 distributions；不把這兩個當成額外下載 wheel。

首次建構在 shell 快取舊 Python 路徑時失敗，已改用絕對路徑建立 venv 及執行 pip，原始 Dockerfile／失敗紀錄保留。安裝 RUN 使用 `--network none` 與 pip `--no-index`；未測試整台 Docker daemon 完全無外網時的 registry 中繼資料解析。

目前固定 image 為 `sha256:5b6afb7de3c3270d6bec09fd6b619224ade665e13dd007503abebc68c9fe2124`；Docker inspect 記錄大小 785,259,271 bytes、預設 uid/gid 1000:1000。沒有因縮小容量改換 XGBoost wheel，仍保留其原相依 NCCL 套件；推論固定 CPU。

## Profile

[profile.json](profile.json)依實際 build 的 image ID 與固定來源產生，經完整數值驗收後採用。不要任意修改 image 或接受 hash 以略過驗證。格式是 strict JSON，key 必須剛好是以下幾個：

```json
{
 "schema": "clean-runtime-profile/1",
 "image": "sha256:<build 後的本機 image ID>",
 "platform": "linux/amd64",
 "base_image": "python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e",
 "requirements_sha256": "<requirements.lock sha256>",
 "wheel_manifest_sha256": "<wheel manifest sha256>",
 "input_manifest_sha256": "<bundle manifest.json sha256>",
 "launcher_sha256": "2b6436cec130b5b838308f3cf7c0470c3eb58ab199663e6c4188b7c533a6a66b"
}
```

`requirements_sha256` 和 `wheel_manifest_sha256` 只是 build 來源的紀錄，由外部的 profile hash 固定住。
啟動器不會讀取 wheel，也不會執行 build。`image` 不能等於舊的固定 image。

## 執行

```
python -B -S containers/clean-runtime/run.py \
  --profile /abs/profile.json --expected-profile-sha256 <hex> \
  --bundle /abs/bundle --expected-manifest-sha256 <hex> \
  --output /abs/parent/new [--dry-run]
```

不接受 `--image`、module path 或其他參數，也不接受參數縮寫。檢查順序如下，任何一步失敗都只在 stderr 印一行短訊息並以 exit 2 結束，不會印出 profile 內容：

1. 路徑必須是絕對路徑。profile 路徑不能含逗號、引號或控制字元，必須是正規化路徑，任何路徑元件都不能是 symlink。
2. 讀取 profile 時使用 `O_NOFOLLOW|O_NONBLOCK`，用 fstat 確認是 regular file，大小上限 64 KiB。
3. 先比對 **profile sha256**，通過後才解析 JSON。解析採 strict 模式，拒絕重複 key、NaN/Inf 和溢位；schema 必須完全符合。
   另外 `launcher_sha256` 必須等於硬編碼的 hash，`input_manifest_sha256` 必須等於 CLI 傳入的值。
4. 從固定的相對路徑 `../../containers/full-rebuild/run.py` 讀取封存入口，只讀一次，比對硬編碼 sha256，
   然後對這份已驗證的 bytes 做 `exec(compile(...))`。模組的 `__name__` 不是 `__main__`，`__file__` 是封存入口的真實路徑。
   之後不會再從磁碟讀取它，也不會修改它。
5. 呼叫 `legacy.check_output(output, [profile], [])`：profile 不可以位於 output 的可寫父目錄之內。
6. 呼叫 `legacy.parse_args` 和 `legacy.prepare(args, <封存入口路徑>)`，原樣沿用 bundle、tool hash、output、uid 和 mount 的隔離規則。
   `resolve_layout` 使用的是封存入口的路徑，不是本 wrapper 的路徑。
7. 舊的固定 image 必須在 argv 中剛好出現一次，而且位置在 `--entrypoint python` 之後。只把這一個元素換成 `profile.image`，
   其他旗標（包括 `--pull never`、`--network none`、各個 mount）都不變，`legacy.IMAGE` 也不改。
8. `--dry-run` 會輸出包含 `profile_sha256, image, manifest_sha256, input_sha256, tool_sha256, argv, dry_run` 的 JSON，
   不會呼叫 Docker，也不會建立 output。正式執行時用 `subprocess.run(list, stdin=DEVNULL)`，不經過 shell，並回傳 Docker 原本的 exit code。

## 測試（已執行）

```
python -B -S -m unittest discover -s containers/clean-runtime -p test_run.py -v
```

- 測試需要封存入口的副本。測試會在 `test_run.py` 的同目錄找 `previous_launcher.py`，找不到時改找 `../full-rebuild/run.py`；兩者都沒有時，相關測試會 skip。
- 測試會把副本複製到暫存目錄，建立 repo 佈局，並把 `run.LEGACY_SHA256` patch 成副本實際的 hash，讓邏輯在副本不同時也能被測到。
  另有 `TestHardcodedConstants.test_provided_copy_matches_hardcoded_hash` 驗證副本確實等於硬編碼 hash。
  本次 hash 確實相同，該項與其餘測試均通過，沒有 skip。
- `TestRealLegacyPrepare` 會實際載入提供的封存入口，並 spy 它的 `verify_bundle` 和 `resolve_layout`，驗證 prepare 走的是封存入口路徑。
  legacy 會拒絕 uid/gid 0，所以以 root 執行時這一組會 skip。
- `TestBuildFilesStatic` 只對 Dockerfile 和 `.dockerignore` 做靜態文字檢查，不等於實際 build。

## 本機已接受 profile

Profile SHA-256：`1d0a332be5279c55d0fcc21adb98bb8b223bd6c1e0af2344832680ce9c1f4c00`。
Bundle manifest SHA-256：`1b8d459404dd0accb3ba7ed1719824118722ad9eb25adfb3f024d77c9f8db6aa`。

重建 image 的 Docker metadata／image ID 可能不同；本輪沒有要求 image tar 逐位元重現。新的 image 必須另立 profile 並通過相同快照輸出驗收，不能只改 profile hash 宣稱等價。未測試遠端主機、其他 CPU、GPU 或其他快照。

封存 pipeline 的 `summary.json` 保留前階段原有 limitation 文字，因此不以其中「未驗證乾淨環境」判定本階段狀態；本階段的 image、profile、build 與輸出綁定由獨立驗收報告（本機紀錄）記錄，未改動既有 summary 格式或原程式。
