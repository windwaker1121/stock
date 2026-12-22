# 七檔來源驗證 v2 容器

固定Python3.11.16、psycopg2 2.9.13／libpq17.11，Linux amd64、UID/GID1000。[映像](image.json)、[wheel](wheel-manifest.json)皆未發布。

建置情境共11檔：此目錄的Dockerfile、requirements.lock、已核對wheel，以及tools/provenance_audit_v2的provenance_audit_v2.py、wire_encoding.py、quote_bundle.py、offline_ingest.py與dependencies四檔。wheel放wheels/，四依賴放dependencies/。不複製測試、資料集或憑證。備妥固定base後執行docker build --pull=false --network=none。pip斷網並hash鎖定，daemon的base解析不保證完全不連網。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=1g --pids-limit=64 -v /absolute/bundle:/input:ro   stock-provenance-audit-v2:local audit --manifest /input/manifest.json   --expected-manifest-sha256 MANIFEST_SHA256 --expected-provenance-sha256 PROVENANCE_SHA256   --require-mode http-capture
```

路徑、tag與摘要為佔位值；預設只顯示help。七檔格式／CLI見[工具](../../tools/provenance_audit_v2/README.md)，驗收（本機紀錄）。沒有網路或DB存取；不接受v1或archived-replay、不讀.env。只核對內部一致性，不證明來源真實性或歷史可用時間。
