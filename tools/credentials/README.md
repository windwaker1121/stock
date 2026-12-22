# 憑證外移工具

`migrate.py` 在本機讀取來源，產生修改副本及未追蹤的 `.env`；不修改來源、不啟動服務，也不把實際值輸出到終端。`stock_env.py` 的初稿由 Claude Code 依全合成需求提出，Codex 審查、修正並整合；實際來源比對、遷移與測試由 Codex 在本機完成。Claude 此輪未讀取真實憑證。

## 已交付

- [環境載入器](../../runtime/stock_env.py) 支援本機設定檔及行程環境變數。舊版程式副本僅留在本機。
- [設定範例](../../runtime/.env.example)：27 個設定名稱，不含實際密碼或 token。
- [開發 PostgreSQL 模板](../../containers/postgres/README.md)：沿用既有卷與建立空 DB 的獨立入口。

## 使用方式

遷移工具使用 Python 3.9+；產生的環境載入器相容 Python 3.7+。不新增第三方依賴。來源選定後，在儲存庫根目錄執行，輸出目錄必須尚不存在：

```bash
python tools/credentials/migrate.py --source /path/to/source --output /path/to/new-copy
python -m unittest discover -s tools/credentials/tests -v
```

`.env` 以權限 `0600` 建立，Git 已排除真實設定與憑證檔；儲存庫根及副本根的 `.dockerignore` 也排除它們。`.env.example` 可以追蹤。程式不依目前目錄任意向上搜尋環境檔，優先使用明訂的 `STOCK_ENV_FILE`，否則讀取 `stock_env.py` 同目錄的 `.env`。行程環境變數優先，包含刻意設定的空值；必要值為空會失敗。

原碼中的 `DB_*`／`POSTGRES_*` 連線設定統一為 `POSTGRES_*`。若原根 `.env` 已定義 `DB_*`，會在遷移時轉入對應 `POSTGRES_*`；既有根設定優先於原碼預設值。以 DSN 字串連線的 PostgreSQL 呼叫改用 driver keyword arguments，避免將密碼插入 DSN；既有以 keyword 傳入的連線（例如獨立 Optuna DB）保留原本參數流程。這是刻意統一連線目標，切換前仍須核對 DB／port。

不同的通知 token 保留不同變數，不以同一值覆蓋；券商 INI 改在記憶體中由環境設定組成，憑證二進位檔仍使用本機檔案路徑。`.env` 不執行 shell、不展開 `$`。解析器拒絕重複 key、無效行及 NUL；輸出器不支援多行值、連續反斜線、反斜線緊接單引號或結尾反斜線，遇到這些值會報錯而不修改其內容，可改用 process environment／外部憑證檔。

## 驗證與範圍

- 18 項假資料測試通過：來源不被覆寫、敏感值不留在程式與範例、不同 token 分離、特殊字元與環境優先順序、券商百分比字元、CLI 參數、缺值在舊重試迴圈前失敗。
- 89 份副本 Python 檔（包含載入器）通過 AST 解析；對已辨識的原始長 token／Authorization 字面值做殘留比對，未在副本的可追蹤內容中找到。這不是對所有歷史封存與二進位檔的全面稽核。
- Compose 使用假密碼測試 `$`、`#`、單引號、反斜線及 `%`，確認解析值保持一致；兩份設定僅有 PostgreSQL、僅綁本機，空密碼拒絕。只執行 `config`，未啟動容器或接觸既有資料卷。
- 不複製 `.env` 原檔、JSON 憑證、`.p12`、資料庫、快取、模型、shell 啟動器或舊 Compose。此工具只針對已盤點的 Python 寫法；新增來源／新的憑證形式需重新審查，不能把它當成通用的秘密掃描器。
- 舊的資料庫重試、爬蟲排程、依賴版本及交易副作用尚未在此修正。完整應用程式沒有執行，也沒有宣稱策略行為或模型數值已通過這輪驗證。
