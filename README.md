# stock

台股研究的離線回測與資料處理工具。這份版本對應 [#3](https://github.com/windwaker1121/stock/issues/3)，由 Claude Code 參與實作，Codex 負責整合與驗收。主力研究對象是 `rich_tanh_v3.py -d 10 --test`，固定區間入口為 [window_v3.py](tools/v3_replay/window_v3.py)。[V3_15](tools/v315_replay/README.md) 和 [delaysell](tools/delaysell_replay/README.md) 是獨立對照。

## 快速檢查

在 Linux amd64、Python 3.11.16 的獨立環境中，從儲存庫根目錄執行以下命令。第一行會下載已鎖定雜湊的套件。後兩行只使用合成資料，無須資料庫、帳戶或模型。

```bash
python -m pip install --require-hashes --only-binary=:all: -r containers/clean-runtime/requirements.lock
python -m unittest discover -s tools/full_features
python -m unittest discover -s tools/v3_replay
```

[離線測試說明](docs/offline-tests.md) 列出其餘工具的相依套件和測試目錄配置。

## 固定區間回測

[特徵重建](tools/full_features/README.md) 產生 115 欄特徵。[V3 固定區間模式](tools/v3_replay/README.md) 使用指定的 89 欄模型。舊版 49 欄重播走不同入口。暖機資料只用於建構特徵，績效從正式回測期開始計算。

以下以已備妥的本機快照為例。`.local/input` 須包含 `prices.csv`、`revenues.csv`、`catalog.json`、`columns.json`、`context.json`、`manifest.json` 和符合檢查條件的 XGBoost `model.json`。輸出目錄不得預先存在。

```bash
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
python tools/v3_replay/window_v3.py .local/input .local/result \
  --warmup-start 2023-12-15 --backtest-start 2025-12-10 \
  --backtest-end 2026-12-22 --as-of 2026-12-22
```

輸出的 `run.json` 記錄日期、暖機長度和檔案雜湊。相同輸入與執行環境可用於檢查數值重現性。歷史訊號當時可取得哪些資訊仍須另外驗證，詳見[時間驗證工具](tools/temporal/README.md)。

## 工具索引

- [乾淨運算環境](containers/clean-runtime/README.md)、[XGBoost 數值診斷](tools/xgb_boundary/README.md)、[調倉頻率研究](tools/frequency_signals/README.md)
- [行情擷取](tools/quote_capture_v2/README.md)、[來源檢查](tools/provenance_audit_v2/README.md)、[匯入驗證](tools/verified_ingestion_v2/README.md)
- [PostgreSQL 開發環境](containers/postgres/README.md) 提供 `compose.empty.yaml`。新環境請用空資料庫範本，另行設定本機密碼。
- [環境設定範例](runtime/.env.example)、[憑證外移工具](tools/credentials/README.md)、[協作流程](docs/planning/workflow.md)

本版只交付工具、測試、建構設定與使用說明。模型、輸入快照、容器映像、原始課程、交易紀錄、舊服務副本及本機驗收報告均未打包。模組文件中的本機紀錄僅描述先前驗證，歷史映像 ID 供比對，無法直接從公開 registry 下載。既有規劃文件保留初期狀態。
