# 七檔行情擷取 v2 容器

固定Python3.11.16、psycopg2 2.9.13／libpq17.11，Linux amd64、UID/GID1000。[本機映像](image.json)與[wheel](wheel-manifest.json)未發布registry。本容器只擷取／解析／封裝，不連DB。

## 建置

先備妥Dockerfile指定base與wheel-manifest.json中雜湊相同的wheel。從repo根目錄準備獨立11檔情境：

```bash
capture_v2_context=$(mktemp -d /tmp/stock-capture-v2.XXXXXX)
mkdir "$capture_v2_context/dependencies" "$capture_v2_context/wheels"
cp containers/quote-capture-v2/Dockerfile containers/quote-capture-v2/requirements.lock "$capture_v2_context/"
cp tools/quote_capture_v2/quote_capture_v2.py tools/quote_capture_v2/wire_encoding.py tools/quote_capture_v2/quote_bundle.py tools/quote_capture_v2/offline_ingest.py "$capture_v2_context/"
cp tools/quote_capture_v2/dependencies/*.py "$capture_v2_context/dependencies/"
# 將已核對的固定 wheel 放入 wheels/，不複製其他資料或憑證
docker build --pull=false --network=none -t stock-quote-capture-v2:local "$capture_v2_context"
```

pip斷網且hash鎖定；daemon的base解析不保證完全不連網。沒有COPY整個repo、測試或資料集。

## 使用

[工具說明](../../tools/quote_capture_v2/README.md)列request schema及七檔格式。沒有參數時只顯示help；實際擷取須明確allow-network與可連線的網路，輸入唯讀、輸出父目錄供UID1000寫入且目標不存在。以下路徑及hash為佔位值，本輪沒有執行這條外部擷取命令。

```bash
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=1g --pids-limit=64   -v /absolute/request-dir:/input:ro -v /absolute/output-parent:/output   stock-quote-capture-v2:local capture --request /input/request.json   --expected-request-sha256 REQUEST_SHA256 --output /output/new-bundle --allow-network
```

固定官方host/path，無任意URL／proxy／登入／CA覆寫。v2保存原始wire及依明確UTF8／MS950規則衍生的UTF8；各自8MiB。時間為本機接收時鐘，不是歷史公告時間；60秒budget是軟上限。

映像驗收（本機紀錄）全在斷網容器的localhost TLS進行。v1 auditor拒絕v2 schema；v2 audit與apply仍待後續，不可用舊inspect成功宣稱provenance已強制驗證。
