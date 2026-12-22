# 單次行情擷取映像

Python 3.11.16、psycopg2 2.9.13／libpq 17.11、Linux amd64、UID/GID 1000。固定官方基底 digest、wheel hash 與實際 image ID 見 Dockerfile、wheel-manifest.json、[image.json](image.json)。映像含固定 Debian CA 檔；缺少 CA 時拒絕連線，沒有關閉憑證驗證的後備路徑。

## 建置

從儲存庫根目錄建立獨立情境；取得 wheel-manifest.json 指定 wheel 並核對 SHA-256 後放入 wheels/。基底需預先備妥，pip 安裝停用網路；Docker daemon 的基底解析不保證完全不連網。

```bash
capture_context=$(mktemp -d /tmp/stock-capture-context.XXXXXX)
mkdir "$capture_context/dependencies" "$capture_context/wheels"
cp containers/quote-capture/Dockerfile containers/quote-capture/requirements.lock "$capture_context/"
cp tools/quote_capture/quote_capture.py tools/quote_capture/quote_bundle.py tools/quote_capture/offline_ingest.py "$capture_context/"
cp tools/quote_capture/dependencies/*.py "$capture_context/dependencies/"
# 放入已核對的 psycopg2_binary-2.9.13 CP311 linux amd64 wheel 至 wheels/
docker build --pull=false --network=none -t stock-quote-capture:local "$capture_context"
```

情境共10檔，不包含資料、憑證、測試或整個儲存庫。預設 `docker run --rm --network=none stock-quote-capture:local` 只顯示說明。

## 驗收與執行範圍

驗收（本機紀錄）在網路停用、根目錄唯讀、非 root、capabilities 清空的容器中進行；僅測試程序啟動本機 TLS 伺服器，正式程式透過測試 connector 讀取既存行情。沒有掛載主機應用程式替換映像中的程式，也沒有對交易所連線。

實際 capture 需要可連線的網路以及明確 `--allow-network`；本階段未啟用。入口只接受固定官方 host/path，沒有任意 URL、proxy、應用層登入憑證或 CA 環境覆寫。使用前應依[工具契約](../../tools/quote_capture/README.md)準備 request/universe，輸入唯讀掛載，輸出父目錄由 UID1000 可寫且新目標不存在。來源目前是否接受請求、回應編碼／欄位是否一致，仍待後續實際來源驗證。

套件、應用程式與 CA 檔的版本／雜湊均有記錄；沒有執行排程、部署或資料庫寫入。
