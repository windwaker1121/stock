# v2 同程序來源驗證與提交容器

固定Python3.11.16、psycopg2 2.9.13／libpq17.11，Linux amd64、UID/GID1000。[映像](image.json)未發布。建置情境12檔：本目錄Dockerfile／requirements.lock、[固定wheel](wheel-manifest.json)放wheels/，tools/verified_ingestion_v2的五個正式Python入口／相依模組，以及dependencies四檔。測試、資料、憑證不入映像；備妥固定base後docker build --pull=false --network=none。pip離線hash鎖定，daemon解析base仍可能連網。

```bash
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=1g --pids-limit=64 --env-file /absolute/private.env   -v /absolute/bundle:/input:ro   stock-verified-ingest-v2:local apply --manifest /input/manifest.json   --expected-manifest-sha256 MANIFEST_SHA256 --expected-provenance-sha256 PROVENANCE_SHA256   --require-mode http-capture
```

上述為佔位示例，須另指定可達目標DB的受控網路；本輪僅全新tmpfs PG17的container網路命名空間，不連原庫。工具從明確五個POSTGRES變數讀取，不自行讀.env；--env-file由Docker載入。預設help不連DB。初始化仍用固定offline_ingest.py init，不由本工具隱式建表。

[工具](../../tools/verified_ingestion_v2/README.md)列出七檔v2格式與退出碼，驗收（本機紀錄）提供結果。驗證後使用同一記憶體資料一次提交，無自動重試；DB結果未知須依event收據查證，不能以錯誤訊息假設回滾。其他writer與舊入口不受此CLI約束；sidecar及wire摘要沒有寫進DB。
