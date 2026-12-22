# 離線營收觀測封存（revenue_observation）

單一標準函式庫模組，提供 `build` / `audit`：把**一個市場、一份已保存的月營收 JSON 本文**與固定 parser 輸出、manifest 封成三檔 bundle。

**驗收狀態：已完成本機驗收。** Python3.11.16／3.13.13各69單元、1990真實列／49CLI／28拒絕、12故障案例及最終容器入口通過。證據（本機紀錄）。

## 這不代表什麼

- `observed_at` 是**呼叫者自行宣告（caller-asserted）**，不是 first_seen、不是來源發布時間、不是 parser 的出表日期、也未驗證；不讀時鐘、不與出表日期比較。
- 不證明來源真實性、歷史可得性、PIT 或證據獨立驗證；`claims` 五項恆為 `false`，`semantic_evidence_ref` 恆為 `null`。
- 改 `observed_at` 並以新的外部 hash 重新建置，是**新的合法 bundle**，不等於來源 revision。
- 回傳值是一般資料，不是權限物件；SHA 只代表一致性。

## API

```python
build_bundle(input_path, expected_sha256, market, expected_period, observed_at, output_dir) -> dict
audit_bundle(manifest_path, expected_manifest_sha256) -> dict
main(argv=None) -> int
```

已知的驗證／輸出失敗拋出 `BundleFailure`：只含固定 `stage` / `code` / `exit_code` 與 `output_reserved` / `manifest_may_exist`，不含輸入內容或例外文字。`KeyboardInterrupt` 與其他非預期例外則原樣傳遞（同樣附上兩個旗標屬性）；API 不保證所有例外都是 `BundleFailure`，由 CLI 統一淨化為固定標籤。CLI 採信 `BundleFailure` 前會檢查 `exit_code` 必須是 exact `int` 且恰等於該 code 的固定結束碼，否則視為 `internal`／`unexpected`（4）。`--help` 的 stdout 寫出／flush 失敗同樣以 `output`／`output_failed`（結束碼 4，`command` 為 `null`，兩旗標 `false`）回報。

參數驗證（皆為 exact `str`）：path 非空且無 NUL；hash 為 64 位小寫十六進位；`market` 為 `twse|tpex`；`expected_period` 為 `YYYY-MM`（年 0001–9999、月 01–12）；`observed_at` 必須是 ASCII `YYYY-MM-DDTHH:MM:SS.ffffffZ`、真實日曆與時間（年 0001–9999、含閏年、拒絕閏秒／offset／空白）。

## CLI

```
python revenue_observation.py build --input PATH --expected-sha256 HEX --market twse|tpex \
    --expected-period YYYY-MM --observed-at 2026-12-01T01:02:03.456789Z --output DIR
python revenue_observation.py audit --manifest DIR/manifest.json --expected-manifest-sha256 HEX
python revenue_observation.py --help
```

每個選項恰好一次；不接受 `--opt=value`、縮寫、未知或重複選項。`--help` 不讀任何檔案。audit 的 manifest 檔名必須是 `manifest.json`，其他成員固定取同目錄的 `raw.bin`、`parsed.json`，不使用 manifest 提供的路徑。

### 輸出

成功：stdout 單行 JSON（完整準備後才寫出）、stderr 無輸出。鍵：`schema`（`revenue-observation-result/1`）、`command`、`status`（`created`｜`verified`）、`bundle_id`、`raw_sha256`、`parsed_sha256`、`market`、`expected_period`、`observed_at`、`observation_basis`、`rows`、`claims`（五個 false）、`output_reserved`、`manifest_may_exist`。build 兩旗標為 `true`；audit 為 `false`（表示本次沒有寫入）。結果不含原文、路徑或逐列資料。

失敗：stderr 單行 JSON，鍵 `schema`（`revenue-observation-error/1`）、`command`（`build`｜`audit`｜`null`）、`status`（`error`）、`stage`、`code`、`output_reserved`、`manifest_may_exist`。不含動態輸入、路徑、檔名或例外文字；parser 錯誤一律只回固定 `parse_rejected`。不在固定清單的標籤由 CLI 淨化為 `internal`／`unexpected`。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 成功 |
| 2 | 引數、依賴、來源、manifest、schema、audit 拒絕 |
| 4 | output 建立／IO／衝突、輸出（stdout）失敗、非預期錯誤 |
| 130 | KeyboardInterrupt |

`argv` 不是 list/tuple 或含非字串時，在辨識 command 前即拒絕（`command` 為 `null`）。

## 固定依賴（parser pin）

每次 build 與 audit 都在解析來源前，**一次**有界讀取 `revenue_observation.py` 旁的 `revenue_json.py`（上限 256 KiB、一般檔案、`O_NOFOLLOW|O_NONBLOCK`），核對 SHA-256 `f9c8efdae767a5e4eac080adfa60ed79874cc22149eb3f803c7ec6260499fa89`，再把**同一份 bytes** compile 後於全新 `types.ModuleType` 執行（`__name__` 非 `__main__`，`__file__` 為實際路徑）。不做 hash 後再 import、不使用快取、不載入 bundle 或使用者指定的程式。不修改、不匯入既有 publisher／auditor。

## Bundle 與 manifest

三檔：`raw.bin`（原文）、`parsed.json`（`parse_response` 回傳 dict 的 canonical bytes，不增刪欄位）、`manifest.json`。

Canonical JSON：`ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(',',':')`，UTF-8 加一個換行。manifest 上限 16384 bytes，鍵與值固定：

```
schema "revenue-observation-bundle/1", mode "offline-saved-body", market, expected_period,
observed_at, observation_basis "caller-asserted", parser_sha256 (固定 pin),
parser_profile "tw-monthly-revenue-json-observed/1",
raw {path "raw.bin", sha256, bytes 1..8388608}, parsed {path "parsed.json", sha256, bytes 1..67108864},
semantic_evidence_ref null, claims {source_authenticity_verified, historical_availability_verified,
evidence_independently_verified, observed_at_verified, database_applied: 全 false}
```

`bundle_id` = canonical manifest bytes 的 SHA-256，只出現在結果，不寫回 manifest。

## Build 流程與寫入

引數 → pin → 有界讀 raw 一次（上限 8 MiB，限制 +1 偵測）→ hash 與 `parse_response` 使用同一份記憶體 bytes（parser 自身也核對 hash）→ 完整準備 parsed／manifest 並檢查大小 → `os.mkdir(output, 0o700)` 預留 → 依序以 `O_CREAT|O_EXCL|O_NOFOLLOW`、mode 0600 寫 `raw.bin`、`parsed.json`、`manifest.pending`（處理 short write／0 write，各自 fsync 後關閉）→ 將 pending hardlink 成 `manifest.json`（不覆寫）→ unlink pending → fsync 目錄。

- `output` 必須不存在（既有空目錄、內容相同的目錄、symlink 一律拒絕且不改動）；parent 必須存在，不建立上層目錄。重試請用新路徑。
- 不讀 env／dotenv／時鐘／亂數／網路／DB，不呼叫 temporal validator，不寫來源檔。
- 同一 raw 以不同 `observed_at` 建置得到不同 bundle_id，`raw.bin` 與 `parsed.json` bytes 相同。

## 失敗殘留（重要）

- 絕不刪除 output 或既有檔，也不做清理重試。**失敗可能留下不完整的目錄與檔案**（含 `manifest.pending`；unlink 失敗時 `manifest.json` 與 pending 並存）。
- `output_reserved`：`mkdir` 一旦成功即為 `true`。`manifest_may_exist`：在 link 嘗試前保守設為 `true`，即使 link 失敗也可能為 `true`。兩旗標在 stdout 失敗、`KeyboardInterrupt` 與 API 例外時都保留。
- **失敗不代表沒有發布**：例如目錄 fsync 失敗時 `manifest.json` 可能已可見。要確認請用 audit。
- 不宣稱 crash durability、不防護惡意祖先目錄、不宣稱多檔 atomic rename。

## Audit 流程（全程唯讀）

引數 → 有界讀 manifest 一次（≤16384）→ **先**核對外部 `expected_manifest_sha256`（解碼／解析之前）→ UTF-8 strict、無 BOM、strict JSON（任何層的重複鍵、NaN／Infinity、浮點、過大整數、非法 UTF-8、過深巢狀皆拒絕）→ 精確 schema／值／型別（`bytes` 只允許 exact `int`，不接受 bool）→ 與 canonical 重新序列化逐 byte 相等 → pin → 檢查目錄項目恰為 `raw.bin`、`parsed.json`、`manifest.json`（拒絕 pending、額外檔、子目錄；symlink／FIFO 在讀取時拒絕）→ 各讀 raw、parsed 一次 → hash 與 bytes 皆吻合 → `parse_response` 一次 → 以記憶體中重新產生的 canonical bytes 與保存的 `parsed.json` 逐 byte 比對（不用 JSON 解析 parsed 檔；因此「竄改 claims／readiness 後重算 hash」的變體會被拒絕）。

注：5000 層巢狀的非法空陣列 manifest，不同 Python 版本可能在 JSON 解碼（`json_invalid`）或 schema 檢查（`schema_invalid`）階段拒絕，兩者都是拒絕（exit 2、不寫檔）。測試已把此案例獨立並允許這兩個 code；此測試期望修正後待重跑，尚未宣稱 Python 3.13 已通過，也不表示兩版本所有錯誤碼必定相同。

不承諾抵抗敵意祖先目錄或並發修改多檔快照；manifest 存在本身不代表完整包。

## 錯誤碼

stage：`arguments`、`dependencies`、`input`、`hash`、`manifest`、`bundle`、`parse`、`prepare`、`output`、`internal`。

code：`invalid_argument`、`file_unreadable`、`file_not_regular`、`file_empty`、`file_too_large`、`hash_mismatch`、`bom_present`、`utf8_invalid`、`json_invalid`、`schema_invalid`、`not_canonical`、`dependency_hash_mismatch`、`dependency_load_failed`、`bundle_entries_invalid`、`raw_mismatch`、`parsed_mismatch`、`parse_rejected`、`parsed_too_large`、`manifest_too_large`、`output_exists`、`output_parent_missing`、`output_failed`、`unexpected_result`、`unexpected`、`interrupted`。

## 容器

[Dockerfile](../../containers/revenue-observation/Dockerfile)：基底為 `python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e`（完整 digest，來自 base-reference）、只 `COPY revenue_json.py revenue_observation.py /app/`、`USER 1000:1000`、`ENTRYPOINT ["python", "/app/revenue_observation.py"]`、`CMD ["--help"]`；無 pip／wheel／環境變數機密。建置 context 只有 Dockerfile 與兩個 `.py`，測試檔不入 image。靜態測試會 assert 完整 FROM 行，避免交付佔位。固定映像已建置並驗收，詳見[容器](../../containers/revenue-observation/README.md)。

## 測試

`test_revenue_observation.py`（stdlib `unittest`、合成資料、無網路／DB）需與 `revenue_observation.py`、真實 `revenue_json.py` 放同一目錄；Dockerfile 靜態測試若找不到 Dockerfile 會略過，否則 assert 完整 FROM（含 digest）。執行方式：`python -m unittest test_revenue_observation`。

涵蓋：兩市場 build／audit、負數／零／大整數精確值、observed_at 邊界、外部 hash 先於解析、pin 改動無副作用、manifest 各類變造、parsed 變造並更新 hash、錯期月、raw tamper、缺檔／extra／pending／symlink／FIFO、新目錄 byte 相等與既有目錄拒絕、輸入 metadata 不變、讀取與 parse 次數、讀完後替換來源、預留前錯誤無 mkdir、write0／short write／fsync／link／unlink／目錄 fsync／中斷／stdout 失敗的旗標與殘留檔、CLI 錯誤遮蔽與結束碼。

另涵蓋help輸出失敗與exit_code錯配。最終兩版本各69tests通過；測試時Dockerfile已提供，沒有跳過靜態檢查。重跑時請在暫存目錄並列本工具三個Python檔及容器Dockerfile。
