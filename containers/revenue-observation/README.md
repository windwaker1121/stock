# 離線營收觀測封存容器

[固定映像](image.json)：Python3.11.16、Linux amd64、UID/GID1000。build context只有本目錄Dockerfile及tools/revenue_observation兩個正式py（revenue_observation.py、revenue_json.py），不含測試／資料／憑證／第三方套件。固定base備妥後docker build --pull=false --network=none，daemon解析base仍可能連網。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=512m --pids-limit=64 -v /absolute/input:/input:ro -v /absolute/output-parent:/output   stock-revenue-observation:20261222t065705z build --input /input/twse.http.bin   --expected-sha256 EXPECTED_RAW_SHA256 --market twse --expected-period 2026-11   --observed-at 2026-12-22T06:26:43.375484Z --output /output/new-bundle
```

路徑與hash是佔位，時間必須由呼叫者明確提供，不能直接沿用示例作真實觀測聲明。output必須新目錄，已有目錄即使相同也拒絕；失敗可能留partial檔，先檢查flag再處理。audit使用相同image、只讀掛載bundle，命令`audit --manifest /input/manifest.json --expected-manifest-sha256 EXPECTED_MANIFEST_SHA256`。預設help。

[工具](../../tools/revenue_observation/README.md)與驗收（本機紀錄）。無HTTP／DB／env需求；未發布映像或正式部署，不證明PIT。
