# 來源紀錄離線檢查容器

固定 Python 3.11.16、psycopg2 2.9.13／libpq 17.11，Linux amd64、UID/GID1000。[實際映像](image.json)記錄本機image ID；基底digest與wheel雜湊在Dockerfile、wheel-manifest.json。沒有發布registry。

## 建置

從儲存庫根目錄準備獨立情境；先備妥固定基底與wheel-manifest.json指定且雜湊一致的wheel。

```bash
audit_context=$(mktemp -d /tmp/stock-audit-context.XXXXXX)
mkdir "$audit_context/dependencies" "$audit_context/wheels"
cp containers/provenance-audit/Dockerfile containers/provenance-audit/requirements.lock "$audit_context/"
cp tools/provenance_audit/provenance_audit.py tools/provenance_audit/quote_bundle.py tools/provenance_audit/offline_ingest.py "$audit_context/"
cp tools/provenance_audit/dependencies/*.py "$audit_context/dependencies/"
# 將核對過的 psycopg2_binary-2.9.13 CP311 linux amd64 wheel 放入 wheels/
docker build --pull=false --network=none -t stock-provenance-audit:local "$audit_context"
```

共10檔，無資料、憑證或測試；pip停用網路且使用hash鎖定。Docker daemon基底解析不保證完全不連網。

## 執行

以下路徑／雜湊為佔位值；輸入可唯讀掛載，不需輸出目錄或DB環境。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL   --security-opt=no-new-privileges --memory=512m --pids-limit=64   -v /absolute/bundle:/input:ro stock-provenance-audit:local audit   --manifest /input/manifest.json --expected-manifest-sha256 MANIFEST_SHA256   --expected-provenance-sha256 PROVENANCE_SHA256 --require-mode archived-replay
```

擷取包改用`--require-mode http-capture`。無參數只顯示help。驗收（本機紀錄）直接測映像內程式，含預設入口兩模式；沒有掛載主機應用程式取代映像內容。這個CLI只檢查一致性，沒有寫庫或強制保護另一次apply。
