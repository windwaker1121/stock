# 純離線時間切分稽核器（split_audit.py）

狀態：**已完成本機獨立驗收**。Python3.11.16／3.13.13各89項單元、300組暴力交集對照、36組微秒邊界及264日期映射診斷通過。證據（本機紀錄）。

## 範圍與限制

- 只稽核**一個明確的 train / validation / test 分配**，檢查時間欄位是否在下列有限規則內部一致。
- 時間與身分（sample_id / asset_id / 分配）全部是 **caller-asserted**，本工具不驗證其真實性。
- `consistent` 只代表「在本檔列出的窄規則內自洽」。**不代表** PIT 成立、holdout 未被看過、資料來源可信、訓練已執行或執行已授權；報告中的 `claims` 五項固定為 `false`，不接受輸入覆寫。
- 不自動產生 split、purge、補值、補標籤，也不訓練、不回測；不讀研究 plan，也不是完整的 experiment-run-record schema。
- 不連網、不連 DB、不讀環境變數、不讀現在時間、不用浮點數或 epoch 秒；只做語法與日曆驗證。全部使用 Python 標準庫。
- 此為窄 profile：同一資產同一 `decision_at` 不支援多 horizon；規則是本案設計，不宣稱為論文原文強制。

## 輸入格式（`temporal-split-input/1`）

恰好這些鍵：`schema`、`time_basis`（固定 `"caller-asserted"`）、`training_cutoff`、`selection_cutoff`、`records`、`partitions`。

- 時間格式：ASCII `YYYY-MM-DDTHH:MM:SS.ffffffZ`，年 0001..9999，真實日曆（含閏年判斷），不接受 offset、naive、閏秒（秒 60）。
- 時間欄位必須存在但可為 `null`；`null` 代表缺資料（blocked），不是格式錯誤。
- `records`：1..10000 筆，每筆恰好 `sample_id`、`asset_id`、`decision_at`、`features_available_at`、`label_start_at`、`label_end_at`、`label_available_at`。
- ID：ASCII `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`。
- `partitions`：`train`、`validation`、`test` 各為 ID 陣列；每個 role 至少 1 個、role 內不重複、三者互斥、聯集恰為全部 sample_id。
- `sample_id` 唯一；`decision_at` 非 null 時 `(asset_id, decision_at)` 也必須唯一。
- JSON 嚴格：UTF-8 無 BOM、拒絕重複鍵、NaN/Infinity、任何數字 token、未配對 surrogate、過深巢狀。bool、數字、null 不能取代字串型欄位。
- 公開 API 也拒絕 `str` / `dict` / `list` 子類別等不精確型別。
- 整份輸入先完整驗證，任何一處不合法就整份拒絕，之後才做稽核。

## 時間規則

A. 全域：缺 training / selection cutoff 各有一個 code；兩者皆有值且 `training_cutoff >= selection_cutoff` → `cutoff_order_invalid`。

B. 每筆 record（兩欄皆有值才比較）：

| 要求 | 違反時的 code |
| --- | --- |
| `features_available_at < decision_at`（相等也不接受） | `feature_not_before_decision` |
| `decision_at < label_start_at` | `label_not_after_decision` |
| `label_start_at < label_end_at`（零期間也擋） | `label_interval_nonpositive` |
| `label_available_at >= label_end_at` | `label_available_before_end` |

C. 依 role：

- train：`decision_at >= training_cutoff` → `train_decision_not_before_fit`；`label_available_at >= training_cutoff` → `train_label_not_available_before_fit`。
- validation：`decision_at <= training_cutoff` → `validation_decision_not_after_fit`；`decision_at >= selection_cutoff` → `validation_decision_not_before_selection`；`label_available_at >= selection_cutoff` → `validation_label_not_available_before_selection`。
- test：`decision_at <= selection_cutoff` → `test_decision_not_after_selection`。

所需欄位為 null 時不做該比較，只記錄 `missing_<field>`（`missing_decision_at`、`missing_features_available_at`、`missing_label_start_at`、`missing_label_end_at`、`missing_label_available_at`）；全域則為 `missing_training_cutoff`、`missing_selection_cutoff`。

D. 三對 role `(train,validation)`、`(train,test)`、`(validation,test)` 的**封閉**標籤區間 `[label_start_at, label_end_at]` 是否有交集：端點相碰也算；跨 asset 同樣保守處理；只使用兩端非 null 且 `start < end` 的區間。每對最多回報一個 witness：把兩邊區間依 `(start, end, sample_id)` 排序後用雙指標找第一個交集（O(n log n)，不產生全部 pair，也不統計總數）。witness 是決定性的，但**不是**完整交集列舉。role 內部區間彼此重疊不算問題。

## 報告（`temporal-split-report/1`）

固定頂層鍵：

- `schema`、`status`（`consistent` | `blocked`）、`time_basis`
- `input_sha256`（`audit_document` 為 `null`；`parse_response` / `inspect_file` 為 raw bytes 的小寫 sha256）
- `records_count`、`partition_counts`（`train`/`validation`/`test`）
- `cutoffs`（`training_cutoff`、`selection_cutoff`，原值）
- `global_codes`（排序去重）
- `record_findings`（依 `sample_id` 排序，只列有 code 者；每筆 `sample_id`、`asset_id`、`role`、`codes`）
- `overlap_witnesses`（依三對 role 固定順序，每對最多一個；`roles`、`sample_ids`、`intersection_start`、`intersection_end`）
- `claims`：`evidence_independently_verified`、`pit_verified`、`holdout_unseen_verified`、`training_executed`、`execution_authorized`，全部固定 `false`

`status` 為 `consistent` 若且唯若 `global_codes`、`record_findings`、`overlap_witnesses` 全為空。records 或各 role ID 陣列的順序不影響報告；輸入物件不會被就地修改，每次回傳全新物件。

## API

- `audit_document(document) -> report`：純計算。
- `parse_response(raw, expected_sha256) -> report`：raw 須為精確 `bytes`、1..8 MiB；先比對 sha256，再 decode / parse。
- `inspect_file(path, expected_sha256) -> report`：先驗參數；以 `O_NOFOLLOW|O_NONBLOCK` 開啟一次、只讀該 fd、需為 regular file、上限 8 MiB。
- `main(argv=None) -> int`。
- 已知錯誤為 `SplitFailure`（固定 stage/code）；非預期例外在 API 原樣傳出，CLI 遮蔽。

## CLI

```
python split_audit.py inspect --input PATH --expected-sha256 HEX64
python split_audit.py --help
```

兩個選項各恰好一次、順序不限；拒絕 `-h`、`inspect --help`、`--opt=value`、重複與多餘參數。

| Exit | 意義 | 輸出 |
| --- | --- | --- |
| 0 | consistent 報告 | stdout 一行 canonical JSON |
| 3 | blocked 報告 | stdout 一行 canonical JSON |
| 2 | 參數／檔案／hash／UTF-8／JSON／schema 拒絕 | stderr error JSON |
| 4 | 非預期錯誤或輸出失敗 | stderr error JSON |
| 130 | 真實 KeyboardInterrupt | stderr error JSON |

Canonical JSON：`ensure_ascii=True`、`allow_nan=False`、鍵排序、compact、結尾換行。
錯誤 JSON 固定鍵 `schema`（`temporal-split-error/1`）、`command`（`"inspect"` 或 `null`）、`status`（`"error"`）、`stage`、`code`；不含路徑、來源內容或例外文字。stage/code 配對固定，未知或錯配標籤會被消毒為 `internal/unknown_failure_label`，exit code 由 stage 決定、不信任例外自帶的值。

Error code（stage 在括號內）：
arguments：`invalid_raw`、`invalid_hash`、`invalid_path`、`invalid_arguments`；
source_file：`open_failed`、`not_regular_file`、`read_failed`；
body：`empty_body`、`body_too_large`、`hash_mismatch`；
decode：`bom_present`、`invalid_utf8`；
json：`json_invalid`、`duplicate_key`、`numeric_token`、`nonfinite_constant`、`nesting_too_deep`、`invalid_unicode`；
schema：`top_not_object`、`keys_mismatch`、`schema_mismatch`、`time_basis_invalid`、`type_invalid`、`id_invalid`、`timestamp_invalid`、`records_count_invalid`、`duplicate_sample_id`、`duplicate_asset_decision`、`role_empty`、`role_duplicate_id`、`role_overlap`、`unknown_sample_id`、`coverage_mismatch`；
internal：`unknown_failure_label`、`unexpected_error`；output：`output_failed`；interrupt：`keyboard_interrupt`。

## 解釋範例

**零期間標籤。** 既有的日期算式查核中，週頻相鄰兩個樣本（2025-01-24 與下一週）都映射到 2025-02-04；日期索引取自真實價格快照，價格值則是合成值。這是標籤索引重複造成的零期間，**不是**實際報酬為零的證據。若把這種樣本寫成 `label_start_at == label_end_at`，本工具會回報 `label_interval_nonpositive`（`status` 為 `blocked`），而不是調整日期或刪除樣本。

**train 標籤跨越 fit 截點。** 設 `training_cutoff` 為 `2024-01-01T00:00:00.000000Z`，某 train 樣本 `decision_at` 為 `2023-12-28...`（早於截點），但 `label_end_at` 為 `2024-01-05...`、`label_available_at` 為 `2024-01-06...`。訓練時該標籤尚未可用，會得到 `train_label_not_available_before_fit`。validation 標籤須在 `selection_cutoff` 之前可用的規則同理；test 標籤可晚於 `selection_cutoff`，但缺值仍是 blocked。

## fixture

`fixture.json` 是最小一致範例（三筆 record、cutoff 明確、標籤完整，且不含任何 claims 欄位）。該範例的時間值為手寫示意，不是真實證據。

## 容器

`Dockerfile` 使用與參考檔相同、固定 digest 的 `python:3.11.16-slim-trixie`，只 COPY `split_audit.py`，以 UID 1000 執行，`PYTHONDONTWRITEBYTECODE=1`，入口為 `python -I -B /app/split_audit.py`，預設參數 `--help`。build context 只需 `split_audit.py` 與 `Dockerfile`。

## 測試

`test_split_audit.py` 使用標準庫 `unittest`，全為合成資料，不執行 subprocess、不連網。其中小規模以暴力全 pair 比對獨立核對「有無交集」。Claude未執行測試；Codex已完成上述兩版本各89項及獨立驗收。原app未修改，只有空檔測試期望修正；另修正Codex容器runner漏掛README。


[固定容器](../../containers/temporal-split-audit/README.md)只包含正式app。單元測試需把本目錄split_audit.py、test_split_audit.py、fixture.json、README.md與該容器Dockerfile放同一臨時目錄，執行python -m unittest test_split_audit；這些測試檔不加入正式image。
