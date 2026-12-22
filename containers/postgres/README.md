# 本機 PostgreSQL 容器設定

兩份 Compose 是獨立入口，只選一份。預設只啟動 PostgreSQL 14，主機綁定 `127.0.0.1:5433`，沒有爬蟲、通知、策略、原始資料或模型。實際密碼只存未追蹤的 `.env`。兩份 Compose 均只驗證設定，尚未啟動；既有卷另以原映像完成備份與隔離還原驗證（本機紀錄），驗證副本已停止。

- `compose.yaml`：使用既有 external volume `stock_pgdata`，卷不存在會失敗，不另建替代卷。啟動前必須確認既有容器已停止、資料卷與主版本吻合，且已有可還原的備份；不要同時用兩個 PostgreSQL 程序開啟同一資料卷。
- `compose.empty.yaml`：建立獨立 project volume `stock-empty-db_empty`，初次啟動只有 PostgreSQL 的初始化資料庫，不含研究表或行情。它不掛載原資料卷，後續重啟會保留自己建立的資料。不要與既有服務同時占用主機埠 5433。

在本目錄操作，先 `cp .env.example .env` 並填入自己的密碼；也可使用重構副本的 `.env`。檢查設定使用 `config --quiet`，避免把展開後的密碼印在終端。以下啟動指令供後續明確選定環境時使用，本輪未執行：

```bash
# 全新空資料庫（從本目錄執行）
docker compose --env-file .env -f compose.empty.yaml config --quiet
docker compose --env-file .env -f compose.empty.yaml up -d

# 沿用既有資料卷：確認上述條件後才執行
# docker compose --env-file .env -f compose.yaml up -d
```

既有資料卷的帳密不會因修改 `POSTGRES_PASSWORD` 初始化環境變數而自動改變；必須填原本有效的值，不把重建容器視為密碼重設。本模板固定 PostgreSQL 主版本，尚未鎖定映像 digest，尚未完成空庫建表與應用程式重建驗收。既有卷的還原驗證使用原映像 ID，並非執行這兩份 Compose。[PostgreSQL 官方映像說明](https://hub.docker.com/_/postgres)

此處的 `.env` 用於 Compose 插值；只有 `environment` 明列的 DB 變數會傳給服務，不會把通知或券商憑證一併傳入。[Docker 插值文件](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)
