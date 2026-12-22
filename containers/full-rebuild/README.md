# 固定快照月頻重建容器入口

`run.py` 只依賴主機 Python 標準函式庫與 Docker。本機固定 image 已完成兩次真實快照驗收；乾淨重建與跨主機移轉尚未驗證。

```sh
python -B -S containers/full-rebuild/run.py \
  --bundle /absolute/path/to/bundle \
  --expected-manifest-sha256 1b8d459404dd0accb3ba7ed1719824118722ad9eb25adfb3f024d77c9f8db6aa \
  --output /absolute/path/to/existing-parent/new-run \
  --dry-run
```

核對 dry-run 後移除 `--dry-run` 執行。輸出父目錄須已存在，`new-run` 須不存在；不得與輸入或工具目錄重疊。需要對本機 Docker 的存取權，啟動器拒絕 uid/gid 0。

Image 固定為 `sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b`，以 linux/amd64、單執行緒 CPU、8 GiB 記憶體上限執行。`--pull never` 不下載 image，執行容器斷網、根檔案系統唯讀，14 個輸入／工具檔唯讀掛載，僅輸出父目錄可寫。

Bundle 的八個輸入及五個程式 hash 必須符合 manifest；manifest 必須符合命令列的外部接受 hash。任何輸入變更都不是已驗收快照，不要自行更新 hash 使它通過。此入口不讀 `.env`、原特徵快取或資料庫，不執行爬蟲、訓練、交易或回測。

完整[工具契約](../../tools/full_rebuild/README.md)、驗收證據（本機紀錄）。
