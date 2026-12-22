# 來源重播封裝容器

固定 Python 3.11.16、psycopg2 2.9.13／libpq 17.11，Linux amd64、UID/GID 1000。基底 digest 與 wheel 雜湊分別記在 Dockerfile、wheel-manifest.json；[實際映像](image.json)記錄本機驗收的 image ID，不表示已推送 registry。重新建置的 image ID 可能不同，需核對內容與驗收結果。

## 建置

從儲存庫根目錄執行。先取得 wheel-manifest.json 指定的 wheel 並核對 SHA-256，再放入下列情境的 wheels/。基底映像需先備妥；pip 安裝階段停用網路，不表示 Docker daemon 的基底解析保證不連網。

```bash
bundle_context=$(mktemp -d /tmp/stock-bundle-context.XXXXXX)
mkdir "$bundle_context/dependencies" "$bundle_context/wheels"
cp containers/source-bundle/Dockerfile containers/source-bundle/requirements.lock "$bundle_context/"
cp tools/source_bundle/quote_bundle.py tools/source_bundle/offline_ingest.py "$bundle_context/"
cp tools/source_bundle/dependencies/*.py "$bundle_context/dependencies/"
# 將已核對的 psycopg2_binary-2.9.13 CP311 linux amd64 wheel 放入 "$bundle_context/wheels/"
docker build --pull=false --network=none -t stock-source-bundle:local "$bundle_context"
```

情境恰好九檔：Dockerfile、lock、兩個入口、四個依賴、一個 wheel；不使用儲存庫根目錄作建置情境，不含原始行情、憑證或測試。pip 使用 `--no-index --require-hashes --only-binary=:all:` 並執行 `pip check`。

## 執行

以下是佔位路徑與雜湊；輸入為已整理的 request/universe/雙市場檔。輸出父目錄需存在且允許 UID 1000 寫入，bundle 目錄本身不能已存在。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL   --security-opt=no-new-privileges --pids-limit=128 --memory=512m --cpus=1   -v /absolute/input:/in:ro -v /absolute/output-parent:/out   stock-source-bundle:local build --request /in/request.json   --expected-request-sha256 REQUEST_SHA256 --output /out/bundle
```

預設命令為 `--help`；封裝流程不讀 .env、不建立資料庫連線。可用同一映像的 `--entrypoint python` 執行 `/app/offline_ingest.py inspect --manifest ... --expected-manifest-sha256 ...`，僅驗證輸入，不寫入資料庫。完整契約與失敗後保留目錄的規則見[工具說明](../../tools/source_bundle/README.md)。

## 實測

驗收紀錄（本機紀錄）：23 項單元、14 組封裝與下游 inspect、三組雙程序競爭與發布前後故障注入。測試正式映像內的程式；原資料庫及既有還原副本維持停止。本階段沒有測試啟動或寫入資料庫。
