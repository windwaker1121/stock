# 月頻離線重建容器入口

在儲存庫根目錄使用 `run.py`，以固定既有映像執行已驗收的特徵快取到月頻選股流程。主機僅需 Python 3 與 Docker；模型、套件與資料均不在執行時下載。

```bash
python3 containers/monthly-offline/run.py \
  --bundle /absolute/path/to/bundle \
  --expected-manifest-sha256 <已固定的64位雜湊> \
  --output /absolute/path/to/outputs/new-run \
  --dry-run
```

確認列出的輸入與輸出後，移除 `--dry-run` 即執行。`outputs` 父目錄需已存在，`new-run` 不得存在。輸出父目錄必須與 bundle、程式目錄分開；不要直接使用含有輸入的專案根目錄。路徑中的逗號、引號、控制字元及 symlink 會被拒絕。

Bundle 固定六個檔案：`manifest.json`、`contract.json`、`package.json`、`reference.json`、`model.json`、`source.parquet`。manifest 先由外部提供的雜湊驗證，另外五檔再依 manifest 驗證；[完整契約與輸出格式](../../tools/monthly_offline/README.md)。使用已驗收的 package/reference；此入口不會自動認可新的訓練模型或特徵資料。

固定映像為 `sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b`，`--pull never`、linux/amd64、CPU 單執行緒、無網路、唯讀根目錄、非 root。輸入與三個程式逐檔唯讀掛載，僅輸出父目錄可寫，不讀取 `.env`。

這是本機已有映像的固定入口，**不是從 Dockerfile 乾淨重建的環境交付**，不能假設另一台主機可直接下載此 image ID。缺少映像時會停止；重建配方及跨主機移轉仍待後續工作。

已驗收 62 項測試、兩次真實資料重建及六組錯誤輸入。驗收結果（本機紀錄）；本機資料與可直接重跑的命令記錄在 `.local/monthly-offline/latest.json` 指向的 `HANDOFF.md`。

本入口只支援 `legacy_replay`。market／system 模式因缺少逐特徵的歷史修訂與可用時間鏈而拒絕；選股輸出不代表歷史可成交結果，也沒有計算報酬。
