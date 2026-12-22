# 估值JSON離線解析容器

[固定映像](image.json)：Python3.11.16、Linux amd64、UID/GID1000。build context只有Dockerfile與tools/valuation_json/valuation_json.py；沒有pip／wheel／資料／憑證。固定base備妥後docker build --pull=false --network=none，daemon解析base仍可能連網。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=512m --pids-limit=64 -v /absolute/saved-input:/input:ro   stock-valuation-json:20261222t071601z inspect --input /input/twse.http.bin   --expected-sha256 EXPECTED_SHA256 --market twse --expected-date 2026-12-21
```

路徑及摘要是佔位，日期須吻合保存資料日。預設單獨help，不讀input；不支援-h或inspect --help。無HTTP／DB／env需求，未發布或部署。[工具](../../tools/valuation_json/README.md)、驗收（本機紀錄）。
