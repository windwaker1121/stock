# 同程序驗證與提交容器

固定Python3.11.16、psycopg2 2.9.13／libpq17.11，Linux amd64、UID/GID1000。[本機映像](image.json)未發布registry；原庫與既有資料卷未切換。

## 建置

從repo根目錄準備獨立情境，先備妥固定base與[wheel清單](wheel-manifest.json)中雜湊相同的檔案。

```bash
verified_context=$(mktemp -d /tmp/stock-verified-context.XXXXXX)
mkdir "$verified_context/dependencies" "$verified_context/wheels"
cp containers/verified-ingestion/Dockerfile containers/verified-ingestion/requirements.lock "$verified_context/"
cp tools/verified_ingestion/verified_ingest.py tools/verified_ingestion/provenance_audit.py tools/verified_ingestion/quote_bundle.py tools/verified_ingestion/offline_ingest.py "$verified_context/"
cp tools/verified_ingestion/dependencies/*.py "$verified_context/dependencies/"
# 將已核對的固定 wheel 放入 wheels/，勿複製資料或憑證
docker build --pull=false --network=none -t stock-verified-ingest:local "$verified_context"
```

情境11檔，pip斷網且hash鎖定；Docker daemon基底解析不保證完全不連網。

## 使用

五個POSTGRES_HOST／PORT／DB／USER／PASSWORD由未追蹤、權限0600的.env傳入，範本見[既有開發容器](../postgres/README.md)。不要將密碼放入命令文字或版本控制。必須先以既有offline_ingest.py init初始化指定的新空測試庫；本入口只有apply，不自動建庫或部署。初始化介面見[固定舊入口](../../tools/offline_ingestion/README.md)。

下列路徑、network與hash為佔位值，只有明確指定的測試資料庫可使用；bridge中的其他容器不會透過主機127.0.0.1抵達DB。為DB與client選定共同隔離network及對應POSTGRES_HOST；本次驗收直接共享斷網tmpfs DB的network namespace，沒有對外埠。

```bash
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges   --network YOUR_ISOLATED_DB_NETWORK --env-file /absolute/private/test-db.env   --memory=1g --pids-limit=64 -v /absolute/bundle:/input:ro   stock-verified-ingest:local apply --manifest /input/manifest.json   --expected-manifest-sha256 MANIFEST_SHA256   --expected-provenance-sha256 PROVENANCE_SHA256 --require-mode archived-replay
```

擷取包選http-capture。無參數顯示help；預期hash須來自操作者核對的包，內部一致性不是來源真實性證明。此命令不下載新行情。

成功輸出會包含sidecar hash，但舊DB schema不保存它；其他writer也不受此入口限制。若回報database_outcome_may_be_unknown=true，保留原事件及輸入，先核對收據，勿改event_id假裝全新事件。重播相同事件的既有收據語意見[工具說明](../../tools/verified_ingestion/README.md)。

驗收證據（本機紀錄）包含固定映像單元、預設入口與兩個新PG17庫的結果；沒有以主機程式掛載替換映像應用。
