# 訊號目標成員狀態機（membership-policy/1）

本目錄提供純標準庫的研究用狀態機 `membership.py`，把「已排序的訊號排名」轉成「提案中的固定兩 slot 目標成員」。它**不**產生訂單、成交、權重、價格、資金曲線、成本或損益，也不做任何 I/O、網路或資料庫存取。

> 狀態：程式與測試由 Claude Code 撰寫，**尚未執行**任何測試；在 Codex 獨立驗收之前，請視為未驗證。

## API

```python
from membership import simulate_membership, MembershipError

result = simulate_membership(events, "direct2")        # 或 "buffer2_hold4"
```

- 只接受兩個固定政策字串：`'direct2'`、`'buffer2_hold4'`（必須是內建 `str` 且完全相符）。沒有自訂參數，也**沒有任何自動最佳化或參數搜尋**。
- 任何不合法輸入都拋出 `MembershipError`（`ValueError` 子類別），訊息為固定的通用文字，絕不回顯使用者提供的值。
- 回傳值是只含 `dict`/`list`/`str`/`int`/`bool` 的嚴格 JSON 物件，與輸入及彼此之間沒有可變別名；呼叫不會修改輸入。

## 輸入驗證（全部輸入在模擬前一次驗證完畢，包含未來事件）

- `events`：內建 `list`，非空，最多 2000 筆。
- 每筆事件：內建 `dict`，鍵恰為 `date`、`ranking`。
- `date`：內建 `str`，標準 `YYYY-MM-DD`（僅 ASCII 數字）且為有效日曆日（`0001-01-01` 至 `9999-12-31`）；日期必須唯一且嚴格遞增。
- `ranking`：內建 `list`，每筆最多 20000 列，全部事件合計最多 500000 列；空 list 代表「無新訊號」；**只有一列直接拒絕**（有效排名至少兩列）。
- 每列：內建 `dict`，鍵恰為 `stock_id`、`score`。
  - `stock_id`：內建 `str`，去除前後空白後非空、長度 ≤ 64、不含 NUL；輸出保留原字串；同一事件內不可重複（以原字串比較）。
  - `score`：內建 `float`（拒絕 `int`、`bool`、float 子類別、numpy 純量），有限值，且以 `struct` float32 打包再解包後數值相等；允許 `±0`。
- 排名必須**已經**依 `score` 遞減、同分依 `stock_id` 遞增（Python 字串比較）排序；不會自動排序或去重，順序不符即拒絕。`0.0` 與 `-0.0` 視為同分。

## 政策規則

初始目標為 `[]`，固定 `slots = 2`。

- **direct2**（`hold_rank = 2`）：每個有效排名直接取前兩列。
- **buffer2_hold4**（`hold_rank = 4`）：
  1. 前一期目標中，仍出現在本期排名且排名索引 `< 4`（前四名）者保留；
  2. 剩下 `2 - 保留數` 個 slot，只能由本期**前兩名**中尚未保留者依排名順序補入（前四名中原本不在目標者不能額外進場）；
  3. 不在本期 eligible 排名中的舊成員一律移出。
- 輸出目標依本期排名順序排列。只要是有效排名（≥ 2 列），**兩種政策每期都恰好 2 個目標**（slot 數不變性）。
- 移出僅為「提案的成員變更」，不代表在真實市場能夠賣出或已成交。

### 與舊版「前兩名含同分」規則的差異

原模型選取所有 `score >= 第二高分` 的股票，同分時可能超過兩檔。本模組**刻意不同**：永遠固定兩個 slot，同分以 `stock_id` 字典序決定，因此**不可**稱為與原政策等價。為了對照，每列提供診斷欄位 `legacy_top2_with_ties_stock_ids`（有效排名時為所有 `score >= 第二列分數` 的 ID，依輸入順序；no_signal 時為 `[]`），以及 `totals.legacy_tie_expanded_observations`（舊規則超過兩檔的觀察數）。此欄位**只作診斷**，絕不用作新目標。

### no_signal（空排名）規則

- 空 `ranking` 標為 `signal_status: 'no_signal'`：沿用前一期目標的 ID 與順序，`retained` 同前一期順序，無進場／出場，`changed = False`，`eligible_count = 0`，`slot_count` 為沿用目標的數量。
- 第一個有效訊號之前的 no_signal 日期，目標維持 `[]`（`slot_count = 0`）。
- 這只是「無新訊號時的提案狀態」，不聲稱可長期持有或成交，也不假裝收到全部賣出訊號。

## 輸出欄位

頂層：`schema='membership-policy/1'`、`profile='signal_membership_only'`、`policy`、`slots=2`、`hold_rank`、`rows`、`totals`、`claims`、`notes`。

每列 `rows[i]`：

| 欄位 | 意義 |
| --- | --- |
| `date` | 事件日期 |
| `signal_status` | `'ranked'` 或 `'no_signal'` |
| `eligible_count` | 本期排名列數 |
| `target_stock_ids` | 本期目標（依本期排名順序） |
| `retained_stock_ids` | 目標 ∩ 前期目標，順序同目標 |
| `entered_stock_ids` / `exited_stock_ids` | 新增／移除成員，字典序排序 |
| `changed` | 以**集合**比較前後目標；只有排名順序改變時為 `False` |
| `slot_count` | `len(target_stock_ids)` |
| `legacy_top2_with_ties_stock_ids` | 舊規則診斷（見上） |

`totals`：`observations`、`ranked_observations`、`no_signal_observations`、`set_changes`、`entered_memberships`、`exited_memberships`、`legacy_tie_expanded_observations`。

- `set_changes` **包含**從空集合到第一個目標的期初進場。
- `entered_memberships` / `exited_memberships` 只是成員增加／移除的「次數」，不是金額、股數、換手率、成本或獲利；不得從這些數字推論淨報酬改善。

`claims` 全部為 `False`：`point_in_time_verified`、`execution_simulated`、`actual_turnover_computed`、`returns_or_costs_computed`。`notes` 以文字說明研究用途、合成狀態、排名僅為標籤不代表可得性、no_signal 沿用為提案、出場不代表可成交、同分規則改變舊規則、計數非換手或獲利。

## 手算範例（分數 6, 5, 4, … 嚴格遞減）

| 期 | 排名 | direct2 | buffer2_hold4 |
| --- | --- | --- | --- |
| 1 | A B C D | A B | A B |
| 2 | C D A B | C D | A B（A 第 3、B 第 4 名仍保留） |
| 3 | C D E A B | C D | C A（A 第 4 名保留、B 第 5 名移出、C 補入） |
| 4 | E D C A B | E D | C A（C 第 3、A 第 4 名保留，無變更） |
| 5 | （空） | E D（沿用） | C A（沿用） |
| 6 | F G E D A C | F G | F G |

## 測試

僅使用標準庫 `unittest`，在本目錄執行：

```bash
python -m unittest test_membership
```

測試涵蓋：上表手算狀態轉移與 totals、只改排名順序不算變更、同分依 `stock_id` 及舊規則同分超過兩檔、首期即為空、連續 no_signal、股票移出 eligible、零／負數／float32 極值分數、無別名與不修改輸入、決定性、未來追加有效事件時的 prefix 不變性、未來事件不合法時整體拒絕，以及所有型別、鍵、順序、重複、日期邊界、數量上限與錯誤訊息不回顯的驗證。

> 再次提醒：上述測試尚未執行，結果須待 Codex 獨立驗收確認。本模組不提供、也不宣稱任何績效結果。

## Codex後續驗收

交付後已在Python3.13.13及固定3.11.16各通過38項單元；五組固定輸入、兩政策共700事件列與獨立「枚舉可行兩成員集合」參考一致，重跑、prefix及無輸入修改／可變物件共用檢查通過。正式程式維持Claude初稿hash，沒有調參。完整證據（本機紀錄）。
