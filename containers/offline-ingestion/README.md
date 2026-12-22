# 離線行情匯入容器

本機已建構並驗收；入口為 `inspect`、`init`、`apply`，使用方式與輸入規格見[工具說明](../../tools/offline_ingestion/README.md)，結果見驗收報告（本機紀錄）。映像不含行情、模型或真實憑證，尚未部署或接上爬蟲。

固定 Python 3.11.16、psycopg2-binary 2.9.13；linux/amd64、USER 1000:1000。官方 base digest 在 Dockerfile，wheel URL／SHA-256 在 wheel-manifest.json，本次映像 ID 在 image.json。建構時 pip 無網路且驗證 wheel hash；base 與 wheel 需事先備妥，這不代表從零下載 base 的整個 Docker daemon 都斷網。

## 準備最小 context

從儲存庫根目錄執行。先將 `OFFLINE_WHEEL` 設為已下載且符合 wheel-manifest.json 的 wheel 絕對路徑。只複製這些檔案，不使用儲存庫根目錄作為 Docker context。

```bash
offline_ctx=$(mktemp -d)
mkdir -p "$offline_ctx/wheels"
cp containers/offline-ingestion/Dockerfile containers/offline-ingestion/requirements.lock "$offline_ctx/"
cp tools/offline_ingestion/offline_ingest.py "$offline_ctx/"
cp -R tools/offline_ingestion/dependencies "$offline_ctx/dependencies"
cp "$OFFLINE_WHEEL" "$offline_ctx/wheels/psycopg2_binary-2.9.13-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --pull=false --network=none -t stock-offline-ingest:local "$offline_ctx"
```

context 應恰有 8 個檔案：Dockerfile、lock、入口、4 個依賴及 1 個 wheel。wheel 被刪除後仍存在較低 COPY layer，沒有宣稱映像完全不含安裝包。

## 執行界線

`inspect` 可用 `--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges`，並只讀掛載輸入。`init`／`apply` 只連明確指定的隔離測試資料庫，以 `--env-file` 注入五個 POSTGRES 參數；入口本身不讀 .env、不採 PG* 預設值、不自動建表或重試 apply。

本次真實資料驗收使用全新 tmpfs PG17，無對外埠且不掛原卷；驗收結束已刪除測試容器與單次密碼。既有空資料庫模板仍在 `containers/postgres/`，不會由此入口自動啟動。初始化分批提交，後批失敗時前批會保留；apply 是單事件交易，但提交回應遺失時仍需以同事件確認結果。
