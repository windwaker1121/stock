# 隔離 DB client 與空 PostgreSQL 17 模板

這是新工具的版本固定入口。既有 `stock-postgres`／`stock_pgdata` 不改動；原本14版模板及備份驗收保留。新的 [compose.empty.yaml](compose.empty.yaml) 僅供未來安裝全新空庫，已驗證設定解析，沒有啟動。預設埠 `127.0.0.1:5434`，獨立卷名 `stock-empty-db17_empty`，不附行情、模型或憑證。

PostgreSQL 固定17.12-alpine及digest；14版在本次只作相容性參考。主版本升級需要另外的遷移流程，不能把17直接接到14資料目錄。[官方版本政策](https://www.postgresql.org/support/versioning/)

## 設定

將 [.env.example](.env.example) 複製為本地未追蹤的 `.env`，自行設定密碼、限制檔案權限；工具從呼叫端明確傳入的環境 mapping 取得憑證，不把值寫回程式。可先只解析設定：

```sh
docker compose --env-file containers/db-ingestion/.env -f containers/db-ingestion/compose.empty.yaml config --quiet
```

本次真正啟動的是另外兩個無主機埠、network=none、PGDATA tmpfs 的合成驗收容器；它們不使用此模板的持久卷。結束狀態見驗收證據（本機紀錄）。

## Client image

[Dockerfile](Dockerfile) 使用已固定的 Python 3.11.16 官方base；[requirements.lock](requirements.lock)只安裝 psycopg2-binary 2.9.13。[wheel-manifest.json](wheel-manifest.json)含官方 PyPI URL、檔名、大小與SHA-256。建構時將該wheel放到隔離 context 的 `wheels/`，先核對雜湊；context只需Dockerfile、.dockerignore、requirements.lock、wheels。pip步驟使用 `--no-index --require-hashes --only-binary=:all:` 且斷網；不把來源程式、資料或 `.env` 放入image。這個wheel只驗證Linux amd64／CPython3.11。

已建成的本機client：`sha256:1f01be27c528cbd7e43109ee75641579f4f5adbcf7f7ef5c7943e9f5f2532b1e`。使用者1000:1000。可在儲存庫根目錄斷網執行單元測試：

```sh
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges --user 1000:1000 --mount "type=bind,src=$PWD/tools/db_ingestion,dst=/work,readonly" --workdir /work sha256:1f01be27c528cbd7e43109ee75641579f4f5adbcf7f7ef5c7943e9f5f2532b1e -m unittest test_ingestion
```

資料庫 API 見[工具文件](../../tools/db_ingestion/README.md)。沒有預設連到既有資料庫的啟動指令。大股票池採明確的小批初始化；尚未整合爬蟲排程或來源完整性標記。
