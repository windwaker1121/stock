# tools/temporal — 離線營收時間點驗證器

`validator.py` 是一個 **離線、僅用標準函式庫**（Python 3.11+）的工具。它依照呼叫端提供的時間證據，計算每個決策時點「當時可以使用哪些營收紀錄版本」。這是 issue #8 的本地延伸，不連網、不連資料庫、不爬蟲、不用模型、不交易。

> **重要**：本工具 **不驗證證據是否為真**。`publication_verified`、`first_seen_verified`、`revision_history_complete` 都是呼叫端（adapter）的宣告，工具只檢查型別與內部一致性。輸出中的 `evidence_independently_verified` 永遠是 `false`。fixture 測試通過也 **不代表** 真實資料正確，缺漏的歷史修訂版本仍然是未解決問題。

## 指令

```bash
python tools/temporal/validator.py tools/temporal/fixture.json      # JSON 輸出到 stdout
python -m unittest discover -s tools/temporal -p 'test_*.py'          # 執行單元測試
```

輸入無效時：stderr 輸出 `{"error": {"type": ..., "message": ...}}`，結束碼為 2（`usage` / `io_error` / `invalid_json` / `invalid_input`）。JSON 中的 `NaN`、`Infinity` 一律拒絕。

CLI 也拒絕重複的 JSON 欄位及數字溢位。時間戳格式限定 `YYYY-MM-DDTHH:MM:SS[.ffffff]` 加 `Z` 或 `±HH:MM`；精度最多六位小數。`delay_seconds` 須能精確表達為整數微秒，不會靜默截斷更細的時間或四捨五入延遲。

## 輸入格式

| 欄位 | 說明 |
|---|---|
| `records` | 紀錄陣列，順序任意 |
| `decisions` | 有時區的 ISO 時間戳陣列，必須以 UTC 嚴格遞增且不重複（等價時刻、未排序都會被拒絕） |
| `mode` | `market` 或 `system`；其他值（如 legacy/approx）一律拒絕，不會默默改用嚴格計算 |
| `delay_seconds` | 選填，預設 0；有限、非負的數字（不可為布林值） |
| `description` | 選填說明文字 |

### 紀錄欄位

- **業務鍵**：`issuer_id`、`metric`、`accounting_basis`、`unit`、`currency`、`period_month`，必須是非空字串。幣別或會計基礎不同就是不同的鍵，彼此不會互相污染。
- `value`：有限的 JSON 數字（不可為布林值）。
- `revision_id`（非空字串）、`revision_seq`（正整數，不可為布林值）、`source`（非空字串）。不存在或 null → **隔離**並寫明原因；`source`／`revision_id` 的空白字串也隔離。其餘型別錯誤（包含字串型的 `revision_seq`）→ 拒絕整份輸入。
- `revision_seq` 是 adapter 依來源證據提供的邏輯版本順序，**工具不會**從標籤、ID 字典序或觀察順序推導。
- `published_at`（帶時區偏移的確切時間）**或** `published_date`（YYYY-MM-DD）＋ `publication_timezone`（IANA 名稱，fixture 使用 `Asia/Taipei`），兩者互斥。
- `publication_verified`、`first_seen_verified`、`revision_history_complete`、`backfill`：若有提供必須是布林值，預設 `false`。
- `first_seen_at`、`processed_at`：選填，帶時區偏移的 ISO 時間。不帶時區（naive）的時間一律拒絕。
- 輸入紀錄不可包含衍生欄位（`available_at` 等）。

### 月份正規化（`normalize_month`）

- `label_convention`：`period_10`（標籤月＝資料月）、`period_plus1_10`（標籤月的前一個月＝資料月）、`unknown`（未提供時視為 `unknown`）。**絕不推測慣例。**
- 已知慣例的 `legacy_label_date` 必須是 10 日。例：`2024-01-10` + `period_plus1_10` → `2023-12`（跨年）。
- 明確的 `period_month` 與推導結果不一致 → 拒絕。`unknown` 必須有明確 `period_month`，且不推測與標籤的關係。
- 選填 `requested_period_month` 必須等於正規化後的月份（例如歸屬月為 `2025-12`，實際請求卻是 `2024-12`，即拒絕）。
- 回傳新 dict，不修改輸入，可重複執行（冪等），保留 `legacy_label_date` 與其他來源欄位。

## 可用時間（`derive_availability`）

- **market**：已驗證的發布時間界限 + `delay_seconds`；未知或未驗證的發布 → 隔離（`publication_unknown` / `publication_unverified`）。不需要觀察時間。
- **system**：必須有已驗證的 `first_seen_at`；可用時間 = max(first_seen, 已驗證發布界限（若有）, processed_at（若有）) + delay。發布未知/未驗證時仍可使用 first_seen，並在 `availability_basis` 標註 `publication_not_used:...`。`backfill` 不改變時間，絕不回溯觀察時間。
- **僅有日期的發布**：保守採用「當地 **次日** 00:00」為上界（不是當日 00:00），`publication_precision = "day"`，basis 標註 `day_bound`；不會捏造 `published_at`。
- 一致性：`processed_at` 早於 `first_seen_at` → 拒絕；最早可能發布時間晚於 `first_seen_at` → 拒絕，包含首次觀測早於公告日期起點的情況。僅有日期的上界晚於同日觀察時間不算矛盾。
- 輸出所有衍生時間皆為 UTC（`...Z`），來源欄位原樣保留。

## 快照（`snapshot` / `run`）

- 嚴格條件：`available_at < decision_at`（相等不算可用）；不同時區表示的同一時刻結果相同。
- 選擇前先驗證**整份**紀錄：同一業務鍵下重複的 `revision_id` 或 `revision_seq` 一律拒絕（即使是完全相同的重複紀錄，請呼叫端自行去重）。
- 發布時序（僅比較已驗證的發布）：以 `revision_seq` 遞增排序，若較新版本的最晚可能發布時間早於較舊版本的最早可能發布時間 → 拒絕；兩個不同版本具有相同確切發布時刻 → 視為模糊而拒絕。僅有日期且相同的界限允許（保留粗精度）。缺少發布時間不會捏造時序。
- 每個業務鍵選擇**最大的可用 `revision_seq`**，而不是最晚觀察或最晚可用的版本：較晚才抓到的舊版本不會覆蓋已可用的新版本。
- 被隔離的紀錄在每個快照的 `quarantined` 中保留；未來才可用的正常紀錄只是不被選取，不會被誤列為隔離。
- 輸出排序固定、與輸入順序無關；同一時點在月/雙週/週排程下結果完全相同；新增未來版本不會改變過去的選擇；不會向前填補到更早時點，也不會跨發行人/月份/會計基礎混用。

## 限制

- **僅為訊號（signal-only）**：不含執行模型、交易日曆、OHLC 推算，**不代表**可以用過去的收盤價交易。
- 不驗證任何外部證據；`revision_history_complete` 只是原樣帶出。
- 沒有 legacy/近似模式；未來若需要近似計算會是另一個獨立工具。
- 時區依賴系統的 IANA tzdata。
- 所有快照會列出整份輸入的隔離紀錄，包含較晚的資料；`quarantined` 僅供品質檢查，不能當成當時可用的特徵。加入合法未來版本時，較早時點的 `selected` 不變；若新增版本本身矛盾，整份輸入會被拒絕。
- 每個歸屬月各保留一筆最新可用修訂，不會自動把多個月份壓成單一最新營收特徵。下游特徵組裝需另訂窗口與缺期規則。
- `fixture.json` 完全為合成資料（假發行人、假數值、假來源）。
