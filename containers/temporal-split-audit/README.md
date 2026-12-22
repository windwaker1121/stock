# 離線時間切分稽核容器

[固定映像](image.json)：Python3.11.16、Linux amd64、UID1000、無第三方套件。建置context僅Dockerfile與tools/temporal_split_audit/split_audit.py。固定base備妥後docker build --pull=false --network=none；daemon解析base仍可能連網。

```bash
docker run --rm --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges   --memory=256m --pids-limit=64 -v /absolute/inputs:/input:ro   stock-temporal-split:20261222t075551z inspect --input /input/split.json --expected-sha256 EXPECTED_SHA256
```

路徑與hash需替換成已保存輸入。退出0為有限時間規則一致，3為blocked報告，2為格式拒絕；都不是PIT或訓練授權。[工具](../../tools/temporal_split_audit/README.md)、驗收（本機紀錄）。沒有DB、env、模型、交易或排程。
