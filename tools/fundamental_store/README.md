# fundamental_store — 營收／估值觀測快照 append-only 保存

> **狀態：本機獨立驗收完成。** Python3.11.16與3.13.13各65項單元、隔離PG17.12的63項驗收及固定容器入口通過。證據（本機紀錄）。原資料庫未啟動或修改。

## 這是什麼／不是什麼

- 一筆 `stock_observation.snapshot_v1` 資料列＝**一個市場、一份完整 body 的一次觀測快照**（例如 TWSE 營收 1,990 家公司整份 = 1 列），**不是** 1,990 筆 legacy rows。
- 保存：原始 bytes（`raw_body`）、固定 parser 完整結果的 canonical bytes（`parsed_body`）、canonical manifest（`manifest_body`）與少量 typed 索引欄位。
- **不做**：回填 legacy `s_*` 表、建立每檔證券的表、更新 head、推論來源 revision、讀時鐘、宣稱 historical first-seen。`parsed_body` 內容之後可以另建查詢 adapter 解讀，本階段不做。
- 同一份 raw 以不同 `observed_at` 保存是**不同 snapshot**，不代表來源修訂；數值修訂（raw 不同）也是新 snapshot。沒有 head／取代語意。
- 不是安全 capability：其他 writer 或 DB 管理員仍可改寫或刪除資料，本工具無法約束。

## 固定輸入

| 檔案 | SHA-256 pin |
| --- | --- |
| `revenue_json.py` | `f9c8efdae767a5e4eac080adfa60ed79874cc22149eb3f803c7ec6260499fa89` |
| `valuation_json.py` | `8fc631a7697e64e67d8274f8fe7ddf5490af1ef7635e109e27714e8a16c0884a` |

- 只載入所選 dataset 的 parser；檔案以 `O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC` 讀一次（必須 regular、≤256 KiB），核對 SHA 後把**同一份 bytes** `compile`+`exec` 成全新 module；不以名稱 import、不放入 `sys.modules`、不使用快取，也不載入 input 提供的任何程式。
- input 也只讀一次（regular、1..8 MiB），先比對 SHA-256，再呼叫 `parse_response(raw, expected_sha256, market, expected_key)` 一次。
- 所有讀檔、hash、parse、序列化及大小上限（parsed ≤64 MiB、manifest ≤16 KiB）都在呼叫 connection factory **之前**完成並保留在記憶體；之後不重開檔、不重新 parse。在 factory 內來源被替換或刪除，提交的仍是先前記憶體中的 bytes。
- 不宣稱防禦惡意的上層目錄（無 sandbox 保證）。

## Canonical bytes 與 manifest

Canonical bytes = `json.dumps(obj, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(',',':'))` 以 UTF-8 編碼後加單一 `\n`。

`parsed_body` 是固定 parser 回傳結果的完整 canonical bytes，**不修改任何欄位**（保留 null／false、原金額字串、缺值、尾零與 parser 自身的 `claims.database_applied:false`）。

Manifest 恰含下列 keys：

```
schema             "fundamental-observation-manifest/1"
dataset            "revenue" | "valuation"
market             "twse" | "tpex"
expected_key       revenue YYYY-MM／valuation YYYY-MM-DD
observed_at        呼叫端提供的 UTC
observation_basis  "caller-asserted"
parser_sha256      固定 pin
parser_profile     parser 結果的 profile
raw_sha256, raw_bytes
parsed_sha256, parsed_bytes
source_rows        parser summary.rows（1..20000 的 int）
claims             {source_authenticity_verified, historical_availability_verified,
                    evidence_independently_verified, observed_at_verified} 全為 false
```

`snapshot_id = sha256(manifest canonical bytes)`，不放在 manifest 內（無循環）。相同 raw＋相同參數＋相同 `observed_at` → 位元相同、ID 相同。

store 結果中的 `database_applied:true` 只代表「本次 DB 交易已提交」，與 `parsed_body` 內 parser 的 `database_applied:false` 範圍不同，兩者並存。

## Python API

```python
inspect_source(input_path, expected_sha256, dataset, market, expected_key, observed_at) -> dict
apply_source(input_path, expected_sha256, dataset, market, expected_key, observed_at,
             connection_factory) -> dict
init_schema(connection_factory) -> dict
main(argv=None) -> int
```

- 參數必須是 exact `str`（不接受子類別）；`connection_factory` 為無參數 callable，**最多呼叫一次，不自動重試**。
- `inspect_source` 不讀 env、不碰 DB、不寫檔。`apply_source` 不會自動 init。
- 參數驗證先於任何讀檔或 connect：`dataset`、`market` allowlist；`expected_sha256` 64 位小寫 hex；`expected_key` 依 dataset（與固定 parser 相同規則，年 0001..9999、真實日曆日）；`observed_at` 恰為 ASCII `YYYY-MM-DDTHH:MM:SS.ffffffZ`、真實日曆、年 0001..9999、無 leap second、無 offset、無預設值；`input_path` 非空、無 NUL、`os.fsencode` 可編碼。
- 已知驗證／DB 失敗拋出 `StoreFailure`：`code`（固定 allowlist）、`stage` 與 `exit_code`（由 code 經固定表推得）、`db_may_have_changed`、`snapshot_id`（64 hex 或 None）。
- 非預期例外與 `KeyboardInterrupt` **原樣傳遞**，並盡可能附上 `fundamental_store_db_may_have_changed`（bool）與 `fundamental_store_snapshot_id` 屬性。CLI 統一遮蔽為 exit 4／130。
- 內部 `_Prepared` 不是 public API；沒有可讓呼叫端自行偽造 prepared 資料再寫入的入口。

## CLI

```
python fundamental_store.py inspect --dataset revenue|valuation --input PATH --expected-sha256 HEX \
    --market twse|tpex --expected-key KEY --observed-at YYYY-MM-DDTHH:MM:SS.ffffffZ
python fundamental_store.py apply   （同六個必填選項）
python fundamental_store.py init
python fundamental_store.py --help
```

- 每個選項恰一次，順序不限；不接受 `--opt=value`、縮寫、未知、重複、多餘參數或預設值。`init` 不接受任何選項。只有單獨的 `--help` 是 help（`-h`、`inspect --help` 皆拒絕），不讀 input、env 或 DB。
- `inspect`／`--help` 完全不讀環境變數、也不 import psycopg2。

### 資料庫設定（僅 init／apply）

必須恰好提供五個非空變數：`POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD`。port 為 ASCII 十進位 1..65535（不接受前導零、正負號、空白）；任何值含 NUL／CR／LF 拒絕。沒有 localhost fallback、不讀 `.env`、沒有使用者 URL／DSN，也不從其他 PG* 變數組 DSN。設定錯誤 exit 2 且不 connect。

驗證後只以明確 kwargs 呼叫 `psycopg2.connect(host=, port=, dbname=, user=, password=, connect_timeout=5)`；呼叫前會從本行程環境移除所有 `PG*` 變數，避免 libpq 自行套用（例如 `PGOPTIONS`）。密碼不出現在命令列或任何輸出。CLI 的 apply 順序：參數 → env → 讀檔／parse／序列化 → connect。

### 成功輸出（stdout 一行 canonical JSON）

所有成功結果固定同一組 keys：

| key | inspect | apply | init |
| --- | --- | --- | --- |
| `schema` | `fundamental-store-result/1` | 同 | 同 |
| `command` | `inspect` | `apply` | `init` |
| `status` | `prepared` | `inserted`／`already_present` | `initialized` |
| `dataset` `market` `expected_key` `observed_at` `observation_basis` `snapshot_id` `parser_sha256` `parser_profile` `raw_sha256` `raw_bytes` `parsed_sha256` `parsed_bytes` `manifest_bytes` `source_rows` | 值 | 值 | 全 `null` |
| `claims`（四項 false） | ✓ | ✓ | ✓ |
| `database_applied` | `false` | `true` | `true` |
| `snapshots_inserted` | `0` | `1`（inserted）／`0` | `0` |
| `db_may_have_changed` | `false` | `true` | `true` |

不輸出 raw／parsed 內容、路徑或 DB 設定。

### 錯誤輸出（stderr 一行）

```
{"code":...,"command":"init"|"inspect"|"apply"|null,"db_may_have_changed":bool,
 "schema":"fundamental-store-error/1","snapshot_id":HEX|null,"stage":...,"status":"error"}
```

不含路徑、DB 設定、SQL、原文、公司資料、例外文字或 pgerror；SQLSTATE 刻意省略。`snapshot_id` 只在已完成 prepare 後才有值。`db_may_have_changed`：factory 尚未被呼叫時為 false；一旦開始呼叫即保守為 true（含 connect、commit、close、輸出失敗）。

### 結束碼與固定 code→stage→exit

| exit | code（stage） |
| --- | --- |
| 0 | 成功 |
| 2 | `invalid_argument`(argument)；`parser_unreadable` `parser_not_regular` `parser_too_large` `parser_hash_mismatch` `parser_load_failed`(parser)；`input_unreadable` `input_not_regular` `input_empty` `input_too_large`(input)；`source_hash_mismatch` `source_rejected`(source)；`parsed_too_large` `manifest_too_large`(serialize)；`env_missing` `env_invalid` `driver_unavailable`(environment)；`schema_missing` `schema_incompatible`(schema)；`identity_conflict` `conflict_row_missing` `readback_mismatch`(identity) |
| 3 | `connect_failed`(connect)；`session_failed`(session)；`database_failed` `database_result_invalid`(database)；`commit_failed`(commit)；`close_failed`(close) |
| 4 | `parser_result_invalid`(parser)；`output_failed`(output)；`unexpected`(internal) |
| 130 | `interrupted`(internal) |

未知或錯配標籤一律清洗為 `internal`／`unexpected`／4；exit code 只由 code 查表，不信任例外上的可變屬性。`source_rejected` 刻意不轉述 parser 的細部 code；需要細節時直接對同一檔案執行該 parser 的 `inspect` CLI。成功 init／apply 後 stdout 輸出失敗為 exit 4 且 `db_may_have_changed:true`（stdout 可能已有部分 bytes，非 0 時不得當成結果）；inspect 輸出失敗為 false。

## 資料庫 schema

只有 `init` 會建立（單一交易內 `CREATE SCHEMA IF NOT EXISTS stock_observation` 與 `CREATE TABLE IF NOT EXISTS stock_observation.snapshot_v1`），不 DROP／ALTER 既存資料、不建其他表、不需 pgcrypto 等 extension、不使用 DB 端 hash 或 server clock。

固定 14 欄，順序固定、全部 NOT NULL、無 default／identity／generated：

```
snapshot_id TEXT (PRIMARY KEY, constraint snapshot_v1_pkey)
dataset TEXT, market TEXT, expected_key TEXT, observed_at TEXT, observation_basis TEXT,
parser_sha256 TEXT, parser_profile TEXT, raw_sha256 TEXT, parsed_sha256 TEXT,
source_rows INTEGER, raw_body BYTEA, parsed_body BYTEA, manifest_body BYTEA
```

命名 CHECK：snapshot_id／parser_sha256／raw_sha256／parsed_sha256 為 64 位小寫 hex；dataset、market allowlist；observation_basis = `caller-asserted`；source_rows 1..20000；`octet_length` raw 1..8 MiB、parsed 1..64 MiB、manifest 1..16 KiB。`expected_key`／`observed_at` 格式由應用程式驗證。

**Catalog guard（init 與 apply 每次執行）**：`pg_class` 必須是 ordinary（`relkind='r'`）且 persistent（`relpersistence='p'`）；`pg_attribute` 欄名／順序／`format_type`／notnull 完全相符且無 default、identity、generated；primary key 恰為 `snapshot_id`。不相容即拒絕，不自動修復。**限制**：CHECK 內容不逐字比對，也不檢查 trigger、rule、RLS、權限或 owner；這不是完整 schema／constraint／security attestation。trigger 等改寫由 INSERT 後的 readback 完整比對偵測。

## 交易語意（apply）

1. factory 呼叫一次；`conn.set_session(isolation_level='READ COMMITTED', autocommit=False)`，確認 `autocommit is False`，`SET LOCAL search_path TO pg_catalog, pg_temp`，並以 `current_setting('transaction_isolation')` 確認為 `read committed`。不沿用 caller session 預設。
2. Catalog guard。
3. `SELECT` 全 14 欄：存在 → 逐欄完整比對（bytea 的 memoryview 轉 bytes、型別需相符）；相同 → `already_present`（不 UPDATE），不同 → `identity_conflict` 並 rollback。
4. 不存在 → `INSERT … ON CONFLICT (snapshot_id) DO NOTHING RETURNING snapshot_id`：
   - 有回傳 → 再 `SELECT` readback 完整比對，不一致 → `readback_mismatch`；一致 → `inserted`。
   - 無回傳（競爭者已提交）→ 下一條 `SELECT`（READ COMMITTED 可見）完整比對：相同 → `already_present`；不同 → `identity_conflict`；查無 → `conflict_row_missing`。不以「沒有回傳」直接視為成功。
5. commit 一次，close。

所有 SQL 為常數、表名全限定、值一律參數化；raw／parsed／manifest 以原始 `bytes` 交給 driver（bytea），不經 float 或解碼重寫。任何錯誤都 best-effort rollback＋close，不重試、不再 connect；rollback／close 的次要錯誤不會覆蓋主要的固定標籤與旗標。**commit 失敗（含 commit 後 transport error）結果未知**：資料可能已落地，rollback 成功也不代表未寫入；重跑同一 apply 會得到 `already_present` 或 `inserted`。commit 成功後 close 失敗回報 `close_failed`（exit 3，`db_may_have_changed:true`，`snapshot_id` 保留，資料已提交）。

**close 失敗的 cleanup（小修）**：commit 成功後若 `conn.close()` 拋出 `Exception`，先 best-effort 呼叫內部 cleanup（rollback 一次、再 close 一次；允許第二次 close，不重新 connect、不重試交易），再維持原本的 `close_failed`／exit 3／`db_may_have_changed:true`／`snapshot_id`，cleanup 的次要錯誤不影響此結果。若該次 `close()` 拋出 `KeyboardInterrupt` 或其他 `BaseException`，同樣先 best-effort cleanup，再原樣 propagate，由外層附加旗標；CLI 為 exit 130 且 `db_may_have_changed:true`。此處的 rollback 只是清理連線，**不能撤銷已 commit 的資料**。

並發 `init` 在極端情況可能因 catalog 競爭失敗（exit 3），重跑即可。

## Docker

`Dockerfile` 使用與 reference 相同的 `python:3.11.16-slim-trixie@sha256:e41613d4…b41e`，以 `RUN --network=none` 從原封不動的 `requirements.lock` 與 `wheel-manifest.json` 所列 wheel（`psycopg2_binary-2.9.13-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl`，x86_64）離線 `--require-hashes` 安裝；只 COPY `fundamental_store.py`、`revenue_json.py`、`valuation_json.py` 到 `/app`，`USER 1000:1000`，`ENTRYPOINT ["python","-I","-B","/app/fundamental_store.py"]`，預設 `--help`。需要 BuildKit。

建置 context 請另建只含 `Dockerfile`、`requirements.lock`、`wheels/<上述 wheel>` 與三個 Python 檔的臨時目錄（不放測試、資料或 `.env`）。

範例（指向**新建**的測試庫，不可連原 stock-postgres／stock_pgdata；`test.env` 由 `.env.example` 複製後填入，驗收後刪除）：

```
docker run --rm --network <test-network> --env-file ./test.env \
  -v "$PWD/samples:/data:ro" IMAGE init
docker run --rm --network <test-network> --env-file ./test.env \
  -v "$PWD/samples:/data:ro" IMAGE apply --dataset revenue --input /data/twse.json \
  --expected-sha256 <HEX> --market twse --expected-key 2026-11 \
  --observed-at 2026-12-22T01:02:03.456789Z
docker run --rm -v "$PWD/samples:/data:ro" IMAGE inspect ...   # 不需 env-file
```

`.env.example` 只有五個安全佔位值（host 為 `.invalid` 佔位、port 5432、無真實密碼）。

## 測試

`test_fundamental_store.py`：標準 `unittest`，fake connection factory（依 psycopg2 connection／cursor API 簽名，bytea 回傳 memoryview，只回應模組內的固定 SQL 常數），不連真實 DB、不啟子程序、不用網路。涵蓋：四種 dataset×market 的 manifest bytes／ID 精確比對；0、負數、大數、64 位、尾零、缺值保留；pin／壞 raw／日期時間全部在 factory 前拒絕；每次只讀／parse／factory 一次；factory 內替換或刪除來源仍提交記憶體內容；既有同 ID 完整比對、逐欄差異衝突、INSERT 競爭後比對、readback 改寫拒絕；set_session、commit 一次、rollback／close、不重試；schema 欄位／型別／default／identity／PK guard；各 DB 階段錯誤、commit 後未知、close 錯誤、rollback 次要錯誤；stdout 失敗與 KeyboardInterrupt 旗標；env 五欄位／port／控制字元、inspect／help 不讀 env；CLI 嚴格解析、錯誤遮蔽與固定 exit；Dockerfile／lock／pin／`.env.example` 靜態檢查。

執行（與 `revenue_json.py`、`valuation_json.py`、`Dockerfile`、`Dockerfile-reference`、`requirements.lock`、`wheel-manifest.json`、`.env.example` 同目錄）：

```
python -m unittest test_fundamental_store
```

**Codex已完成獨立驗收**：兩版本各65單元、四真實快照／3980來源列逐byte、重播ctid/xmin不變、並發同ID、故障回滾與未知提交旗標，詳見驗收證據（本機紀錄）。初版62單元全通過；審查後補close錯誤cleanup與3項測試。


單元測試需組裝臨時目錄：本目錄四個Python檔，加上[容器目錄](../../containers/fundamental-store/README.md)的Dockerfile、requirements.lock、wheel-manifest.json、.env.example，並將既有[Dockerfile](../../containers/verified-ingestion-v2/Dockerfile)複製為Dockerfile-reference。測試不連資料庫。正式image不包含這些測試檔。
