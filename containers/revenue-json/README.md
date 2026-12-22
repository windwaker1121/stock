# 營收JSON離線容器

固定Python3.11.16、Linux amd64、UID/GID1000；[映像摘要](image.json)。建置目錄只放本目錄Dockerfile及tools/revenue_json/revenue_json.py，兩檔即可，不含測試、資料、pip或第三方套件。固定base備妥後以 `docker build --pull=false --network=none` 建置；daemon解析base仍可能連網。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=512m --pids-limit=64 -v /absolute/saved-input:/input:ro   stock-revenue-json:20261222t063625z inspect --input /input/twse.http.bin   --expected-sha256 EXPECTED_SHA256 --market twse --expected-period 2026-11
```

預設命令help不讀檔。輸入摘要須由呼叫者明確提供；示例路徑與摘要為佔位。沒有DB或網路下載；成功解析仍readiness=false。[工具](../../tools/revenue_json/README.md)、驗收（本機紀錄）。映像未發布。
