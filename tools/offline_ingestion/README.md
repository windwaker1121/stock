# 離線報價匯入入口（offline_ingest.py）

把本機固定檔案依序走過「讀檔與雜湊核對 → 封存文字還原 → 雙市場解析 → 版本收據」的薄層 CLI。採 fail-closed 設計：任何一步不符就停止，不再往下執行，也不自動重試。在連線資料庫之前發生的錯誤（讀檔、hash、解析、`prepare_event`、環境與連線參數）不會寫入任何東西；連線之後的邊界如下（詳見〈交易語意〉）：

- **init** 不是原子操作：失敗時，先前已提交的 bootstrap 批次會保留，不會自動復原。
- **apply** 的單一交易若在 COMMIT 確認時中斷，提交結果可能不明（`database_outcome_may_be_unknown=true`），實際上可能已經寫入。

本入口不含 HTTP、爬蟲、排程、原始策略、模型、訓練、交易或公開發布功能。四個已驗收模組（`dependencies/archive.py`、`quotes.py`、`ingestion.py`、`receipts.py`）以固定 SHA-256 鎖定後重用，不複製它們的演算法。

> **Codex 驗收完成（2026-12-22）**：固定 Python 3.11.16 runtime 的 110 項單元測試全數通過、無略過；14 組獨立事件比對與 18 組拒絕案例通過。新建容器內的入口在全新 tmpfs PG17 完成 6,228 筆行情、56,052 個數值逐位元比較及重播／修訂／回滾驗收。初次 UUID 測試資料錯誤及修正紀錄均保留於驗收證據（本機紀錄）。

## 交付檔案

| 檔案 | 用途 |
| --- | --- |
| `offline_ingest.py` | CLI 入口，只在 import 時使用標準函式庫，import 時不做任何 I/O |
| `test_offline_ingest.py` | 單元測試（合成資料＋假資料庫函式），**110 項全數通過** |
| [Dockerfile](../../containers/offline-ingestion/Dockerfile) | 乾淨、離線、非 root 的執行映像 |
| [requirements.lock](../../containers/offline-ingestion/requirements.lock) | 與既有檔相同的唯一鎖定行（psycopg2-binary 2.9.13，含 hash） |
| `README.md` | 本文件 |

## 命令介面（固定）

```
python offline_ingest.py inspect --manifest PATH --expected-manifest-sha256 HEX
python offline_ingest.py apply   --manifest PATH --expected-manifest-sha256 HEX
python offline_ingest.py init    --universe PATH --expected-universe-sha256 HEX
```

- `HEX` 必須是 64 個**小寫**十六進位字元，格式錯誤會在讀任何檔案之前就拒絕。
- 沒有輸出檔、密碼或 DSN 參數，也不會自動載入 `.env`。
- `--help` 會印出一般說明並以 0 結束。
- 參數錯誤時不回顯未知參數或使用者提供的值（使用自訂 argparse 錯誤處理）。不允許選項縮寫，同一選項重複出現視為錯誤。

### inspect：不連資料庫

1. 核對 manifest、universe 與兩市場的原始檔。
2. 依賴模組先驗證 hash 再載入。
3. 還原兩市場文字並核對解碼後的文字 hash。
4. 呼叫一次 `quotes.parse_day` 解析兩市場。
5. 呼叫 `receipts.prepare_event` 產生事件摘要。

inspect **完全不讀取 POSTGRES_\* 環境，也不建立連線**，因此不需要任何資料庫憑證。

### apply：提交一個版本事件

先完成與 inspect 相同的全部驗證與 `prepare_event`，之後才讀取環境並建立連線工廠，呼叫一次 `receipts.submit_event`。這一次交易會寫入整日兩市場價格、收據與 head。

- 不自動建表（不會自動 bootstrap），也不自動重試。
- 以相同事件重送時，沿用 receipts 已驗證的冪等規則，回傳 `already_applied`。

### init：分批建立或驗證空 schema

1. 只讀取並核對 universe 檔（以及依賴模組）。
2. 在任何連線之前驗證全部股票代號。
3. 代號排序後每 100 個一批，逐批呼叫 `ingestion.bootstrap(connect, batch)`。
4. 全部批次完成後呼叫 `receipts.initialize_receipts(connect)`。

## manifest 格式（offline-quote-input/1）

以下範例的 UUID、日期、觀測時間與 hash 都是**合成佔位值**，不是真實資料：

```json
{
  "schema": "offline-quote-input/1",
  "event": {
    "event_id": "11111111-2222-4333-8444-555555555555",
    "source_date": "2024-01-02",
    "revision": 1,
    "parent_event_id": null,
    "observed_at": "2024-01-02T14:30:00.000000Z"
  },
  "universe": {
    "path": "universe.json",
    "sha256": "<universe.json 原始位元組的 64 位小寫 hex SHA-256>"
  },
  "markets": {
    "twse": {
      "path": "twse.txt",
      "encoding": "utf8",
      "sha256": "<twse.txt 原始位元組的 SHA-256>",
      "text_sha256": "<還原後文字 UTF-8 編碼的 SHA-256>"
    },
    "tpex": {
      "path": "tpex.archive",
      "encoding": "legacy-string-base64",
      "sha256": "<tpex.archive 原始位元組的 SHA-256>",
      "text_sha256": "<還原後文字 UTF-8 編碼的 SHA-256>"
    }
  }
}
```

規則：

- 每一層都必須**剛好**是上面列出的鍵，多一個或少一個都會拒絕。
- `event_id` 與 `parent_event_id` 必須是正規小寫 UUID。
- `revision` 必須是 1..2147483647 的整數，`true` 等布林值不算。revision 為 1 時 `parent_event_id` 必須是 `null`；大於 1 時必須是另一個不同的 UUID。
- `source_date` 必須是 `YYYY-MM-DD` 格式的有效日期。
- `observed_at` 必須**剛好**是 `YYYY-MM-DDTHH:MM:SS.ffffffZ` 格式（六位微秒、UTC）。這只是呼叫端宣告的觀測時間，**本工具不驗證它是實際公告時間**。
- 路徑只能是固定的 manifest 同目錄檔名：
  - universe 只能是 `universe.json`。
  - 市場檔：encoding 為 `utf8` 時是 `twse.txt`／`tpex.txt`；為 `legacy-string-base64` 時是 `twse.archive`／`tpex.archive`。
  - 不接受 `..`、絕對路徑、子目錄或其他動態檔名。
- manifest 本身可以是任意檔名的一般檔案。

universe 檔是嚴格 JSON：非空、最多 10000 筆、不重複的 ASCII 數字字串（3..12 碼）。輸出中的 `universe_file_sha256` 是**檔案原始位元組**的 hash；`universe_sha256` 則是**語意** hash，也就是排序後緊湊 ASCII JSON 列表的 hash。兩者刻意區分。

## 驗證順序與檔案讀取

- 每個檔案只以 `os.open(O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC)` 開啟一次，用 `fstat` 確認是一般檔案，再以上限加 1 的有界讀取偵測讀取期間的檔案成長。
- 拒絕 symlink、FIFO 與目錄。
- 檔案大小上限：

  | 檔案 | 上限 |
  | --- | --- |
  | manifest | 64 KiB |
  | universe | 256 KiB |
  | 每個依賴模組 | 256 KiB |
  | UTF-8 市場檔 | 8 MiB |
  | legacy 封存檔 | 16 MiB |

- 順序如下：
  1. 核對 manifest hash，之後才做 JSON 解碼。
  2. 讀取並核對 universe 與**兩個**市場檔的原始 hash。
  3. 解碼 universe。
  4. 讀取並驗證四個依賴模組的 hash，再執行它們。
  5. 解碼兩市場文字（UTF-8 嚴格解碼或 `archive.decode_legacy_string`），並核對文字 hash，BOM 與換行都計入。
  6. 呼叫一次 `parse_day`。
  7. 呼叫 `prepare_event`。
  8. （僅 apply）讀取環境並連線。
- JSON 一律嚴格解析：拒絕重複鍵、NaN／Infinity、溢位浮點數、無效 UTF-8、BOM 與尾端多餘資料。所有驗證錯誤都只回傳固定的通用代碼，不回顯任何輸入。

## 固定依賴

- 依賴模組固定從「腳本所在目錄/`dependencies/`」讀取，四個檔案全部通過寫死的 SHA-256 核對之後才開始執行任何一個。
- 執行時編譯並執行**已驗證的位元組**，不重新依路徑讀取。執行期間暫時把模組登記到 `sys.modules`，讓 `receipts` 的 `import ingestion` 綁定到已驗證的 `ingestion`；結束後還原。
- 不從 cwd 或使用者指定的模組路徑 import。
- 每個命令都重新讀取並驗證依賴，沒有快取捷徑。
- `ingestion.py` 會 import psycopg2，所以三個命令都需要固定 runtime 內的 psycopg2。
- 全程不使用任何物件反序列化（不呼叫 `pickle.loads` 或 Unpickler）；legacy 封存由 `archive.py` 以固定位元組文法解析。

> 測試可改用 `offline_ingest.DEPENDENCY_DIR` 或 `read_dependency_sources(dep_dir)` 指向副本。正式執行時不會更改它，CLI 也沒有對應參數。

## 環境變數

只有 apply 與 init 會讀取環境，且只接受下列五個非空字串：

```
POSTGRES_HOST  POSTGRES_PORT  POSTGRES_DB  POSTGRES_USER  POSTGRES_PASSWORD
```

- 不使用 `PG*` 預設值；讀取後會從本行程環境移除 `PG*` 變數，避免 libpq 拿來當預設值。
- 不載入 `.env`，也不搜尋使用者設定。
- 連線透過 `ingestion.connect_from_env(env, attempts=1, delay=0)`，只嘗試一次。
- 容器環境下請用 `docker run --env-file` 注入單次測試憑證（這是 docker CLI 的功能，不是本程式讀檔）。
- 輸出中不包含主機、密碼或連線字串。

## 輸出與結束碼

成功時 stdout 輸出一行 JSON（`allow_nan=False`），stderr 為空。

inspect 的頂層鍵：

- `schema="offline-quote-result/1"`
- `command="inspect"`
- `status="prepared"`
- `manifest_sha256`
- `prepared`：`receipts.prepare_event` 的公開結果
- `parser_report`：`parse_day` 的日報告
- `claims`：三項皆為 `false`（`historical_availability_verified`、`source_authenticity_verified`、`production_deployed`）

apply 的頂層鍵與 inspect 相同，另加 `receipt`（`submit_event` 的公開結果）。`command="apply"`，`status` 為 `applied` 或 `already_applied`。

init 的頂層鍵：

- `schema`、`command="init"`、`status="initialized"`
- `universe_file_sha256`、`universe_sha256`、`universe_size`
- `batch_size=100`、`batches_completed`
- `tables_created_count`、`tables_checked_count`
- `receipt_schema`
- `claims`

注意：`tables_checked_count` 是各批次的**累加**值。每批都會重新檢查 `date`、`pe_date`、`stock_name` 三張基本表，所以這個數字不等於不同資料表的實際總數。

失敗時 stdout 為空，stderr 輸出一行 JSON，鍵固定為：

- `schema="offline-quote-error/1"`、`status="error"`
- `command`：`inspect`／`apply`／`init`／`null`
- `stage`：固定的短標籤
- `code`：固定的通用代碼
- `database_outcome_may_be_unknown`：布林值
- `batches_completed`：整數
- `sqlstate`：`null` 或經驗證的 5 碼大寫英數

錯誤輸出不含原始例外、路徑、輸入值、環境值或 traceback。`EventConflict` 只輸出已知的 kind 代碼。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功（含 `--help`） |
| 2 | 輸入、用法或依賴錯誤（含環境缺漏、連線參數無效） |
| 3 | 資料庫錯誤（連線失敗、衝突、schema 不符、交易失敗） |
| 4 | 非預期錯誤 |
| 130 | 被中斷（KeyboardInterrupt） |

## 交易語意（重要）

### init 不是原子操作

每 100 檔一批，每批是**獨立交易**，最後的收據 schema 又是另一個交易。

- 後面的步驟失敗時，先前已提交的批次會保留，不會 DROP、ALTER 或自動復原。
- 錯誤輸出的 `batches_completed` 是已確認提交的 bootstrap 批次數。
- 如果收據階段在 COMMIT 確認時中斷，該階段實際上可能已經提交；錯誤不會宣稱「全部已回滾」。
- init 可以重複執行：已存在且結構正確的表只做驗證，所以重跑可以接續完成。
- 部分完成的 init **不代表正式部署**。

### apply 的提交確認可能不明

`database_outcome_may_be_unknown` 的標示方式：

- **`false`**：確定在寫入前就失敗的情況，包括準備階段錯誤、環境缺漏或連線參數錯誤、已知發生在寫入前的連線失敗，以及 `EventConflict`（衝突）。
- **`true`**：其他資料庫錯誤一律保守地標示為不明，包括某些實際上發生在提交前的失敗，因為無法排除 COMMIT 回應遺失的可能。

遇到 `true` 的情況，請**沿用完全相同的事件檔（同一份 manifest，同一個 `event_id`）再執行一次 apply**：

- 已提交的話會得到 `already_applied`。
- 未提交的話會正常套用。

**不要為了重試而建立新的 `event_id`。** 本工具不會自動重試。

## 驗證範圍與限制

- hash 只代表「輸入固定、內容完整」，**不證明來源真實性、公告時間、歷史可得性或授權**，所以 `claims` 永遠是 `false`。
- 只驗證固定的 `quote-csv-profile/1` 雙市場 CSV 規格與 universe。其他格式或來源一律拒絕，不做任何推測。
- inspect 不連資料庫。

## 容器（離線建構、非 root）

建構 context 只需要以下內容，Dockerfile 也只 COPY 這些路徑：

```
wheels/psycopg2_binary-2.9.13-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
requirements.lock
offline_ingest.py
dependencies/archive.py dependencies/quotes.py dependencies/ingestion.py dependencies/receipts.py
```

映像內容：

- base 為既有檔中固定 digest 的官方 `python:3.11.16-slim-trixie`。
- 在 `RUN --network=none` 中以 `--no-index --find-links --require-hashes --only-binary=:all: --no-cache-dir` 安裝唯一的 wheel，再執行 `pip check`，之後刪除暫存 wheel 與 lock。注意：被 COPY 進來的 wheel 仍會留在較下層的 layer 中。
- `USER 1000:1000`，並設定 `PYTHONDONTWRITEBYTECODE=1` 與 `PYTHONUNBUFFERED=1`。
- `ENTRYPOINT ["python","/app/offline_ingest.py"]`，`CMD ["--help"]`。
- 不含環境密鑰、資料、模型或排程。
- wheel 是 x86_64 版本，需要以 linux/amd64 平台建構。`RUN --network` 需要 BuildKit。

使用示意；請先依[容器建構說明](../../containers/offline-ingestion/README.md)準備最小 context。實際驗收命令及結果保存在證據目錄。

```sh
docker build --platform linux/amd64 -t stock-offline-ingest:local .

# inspect：完全斷網、根目錄唯讀、輸入唯讀掛載
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges \
  -v "$PWD/input:/input:ro" stock-offline-ingest:local \
  inspect --manifest /input/manifest.json --expected-manifest-sha256 <64位小寫hex>

# init / apply：只接到隔離的測試網路，以 --env-file 注入單次憑證
docker run --rm --network <隔離測試網路> --read-only --cap-drop ALL \
  --security-opt no-new-privileges --env-file <單次憑證檔> \
  -v "$PWD/input:/input:ro" stock-offline-ingest:local \
  apply --manifest /input/manifest.json --expected-manifest-sha256 <64位小寫hex>
```

本次不提供 compose 檔。既有的空 PG17 範本仍然獨立保留，本交付**不會**自動或暗中啟動它，也不會掛載 `stock_pgdata` 或啟動原有的 stock-postgres。新映像不會部署或切換既有排程。

## 測試

```sh
python -m unittest -v test_offline_ingest   # 在固定 runtime 內、於本目錄執行（已驗收）
```

- **真實依賴＋合成文字**：依 `quote-csv-profile/1` 規格手寫極小的 TWSE／TPEX 合成文字，交給真實的 `archive`、`quotes` 與 `receipts.prepare_event` 處理。這些測試需要可 import psycopg2，否則會標記為 skip。
- **假資料庫**：`connect_from_env`、`bootstrap`、`submit_event`、`initialize_receipts` 使用假函式，但拋出的是釘選模組的**真實**例外類別。測試不連任何資料庫，也不使用網路。
- **涵蓋項目**：
  - 嚴格 JSON
  - 檔案大小上限、成長偵測、symlink／FIFO／目錄
  - 精確鍵與固定路徑
  - 日期、revision、UUID、觀測時間
  - universe 型別
  - hash 先於解碼、全部來源 hash 先於解析
  - 依賴 hash 先於執行、每個命令重新驗證
  - archive／UTF-8 等價、文字 hash 錯誤、市場日期錯誤、零選取列
  - 兩市場都驗證完才連線、不讀 `.env`
  - inspect 不碰資料庫
  - apply 只提交一次、收據狀態、衝突、遮蔽敏感資訊
  - init 分批計數、可重跑、部分失敗與 `batches_completed`
  - 非預期例外與惡意訊息／參數不洩漏
- 真實資料庫驗收（tmpfs PG17、既存回應、三日 apply、重播、A→B→retry A 等）由 Codex 另外進行。

## 供測試使用的公開函式

`main(argv=None) -> int`、`build_parser`、`read_bounded_file(path, limit, stage)`、`strict_json_loads(raw, stage)`、`validate_manifest(doc)`、`parse_universe_bytes(raw, stage)`、`semantic_universe_sha256(ids)`、`read_dependency_sources(dep_dir=None)`、`exec_dependencies(sources)`、`load_pinned_dependencies(dep_dir=None)`、`load_manifest_inputs(path, expected, ctx)`、`prepare_inputs(inputs, deps, ctx)`、`read_postgres_env(environ=None)`、`run_inspect`／`run_apply`／`run_init(path, expected, ctx)`、`CliFailure`、`Context`。

- `main()` 是唯一會輸出的入口：成功時把結果 JSON 印到 stdout，失敗時把錯誤 JSON 印到 stderr（`--help` 則印出說明），並回傳結束碼。它透過 `_RUNNERS` 分派命令。
- 其餘輔助函式都**不會**寫入 stdout 或 stderr：它們回傳結果（dict、tuple 等），失敗時拋出 `CliFailure`，由 `main()` 負責轉成錯誤 JSON 與結束碼。


依賴副本與既有模組逐位元相同，來源見 `dependency-manifest.json`；更新必須同步審查與重新驗收，不能只替換檔案繞過入口固定的雜湊。
