# 營收／估值觀測快照容器

[固定映像](image.json)：Python3.11.16、psycopg2-binary2.9.13、libpq17.11、Linux amd64、UID1000。原始資料、測試與密碼不在image。預設help；程式使用python -I -B。

建置臨時context僅六檔：本目錄Dockerfile、requirements.lock、wheels/中wheel-manifest.json指定的既有wheel，以及tools/fundamental_store/內三個正式Python檔（不含test）。固定base備妥後docker build --pull=false --network=none；daemon解析base仍可能連網。wheel以require-hashes離線安裝。

init／apply需要五個POSTGRES變數，由未追蹤的私人env搭配Docker --env-file傳入，範例見[.env.example](.env.example)。佔位值不能直接連線；不要改成指向原stock-postgres／stock_pgdata。inspect只讀掛入的來源檔，不需env／DB。正式工具與完整CLI見[工具文件](../../tools/fundamental_store/README.md)。

本次只在全新networknone、無主機埠、tmpfs的PG17.12做驗收；客戶端共享該container網路namespace連loopback。暫存庫與env已刪除，沒有部署、排程、原卷切換或legacy欄位回填。驗收（本機紀錄）。
