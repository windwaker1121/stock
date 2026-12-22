# 營收月份動能決策取樣（合成事件研究 profile）

`sampling.py` 提供純函式 `sample_momentum(payload, series, lags)`：在每個決策時點，先交由本目錄固定的 `validator.py`（公開 `run`）選出當時可用的各月份版本，再依**會計月份**組裝精確的月份比值特徵。只用 Python 標準函式庫；無檔案／網路／環境變數／目前時間存取，無 CLI。

> 本工具只產生 signal-only 合成事件特徵：不訓練模型、不交易、不提供真實交易日曆或成交時點，也不代表真實歷史 point-in-time（PIT）驗證。

## 新定義 `ratio_lag(k)` 與原 `mom(n)` 的差異

- 原模型候選 `mom(n)` 是營收序列上的 `(rev / rev.shift(1)).shift(n)`；若先把營收展開成週資料再 shift，`n` 就變成「週數」，特徵意義已改變。本工具**不修改**原 `mom` 定義，輸出也**不宣稱**可與原模型 mom 欄直接互換。
- 本工具的 `ratio_lag(k)`：`value = float(anchor−k 月的值) / float(anchor−k−1 月的值)`。`k` 是**日曆會計月份**的 lag，不是決策列數或週數。
- **anchor**：每條 series 在該決策時點「已選定版本中最大的 `period_month`」（`anchor_policy='latest_available_period'`）。因各公司發布進度不同，**同一決策時點不同公司的 anchor 可能不同**；無任何可用月份時 anchor 為 `None`。
- **缺月不跳過**：月份以精確日曆減法計算（跨年正確），缺任何一個精確月份即輸出缺值原因，不會改用前後月份補值，也不看隔離列或未來版本。
- 修訂舊月份（例如較晚公布的 1 月修訂值）可在 anchor 不變時改變分母與比值；新增未來版本不會改寫較早決策的輸出。

## 輸入

- `payload`：精確 `dict`，格式沿用 `validator.run`（`records`／`decisions`／`mode`／`delay_seconds`／`description`），`mode` 只能 `market` 或 `system`。嚴格 `available_at < decision_at`、日期精度上界（當地次日 0 時）、延遲、system 首次觀測、回補與 `revision_seq` 選擇等語意全由 validator 決定，本工具不改動。
- `series`：非空 list/tuple，最多 500 條；每項為恰含 `issuer_id, metric, accounting_basis, unit, currency` 五鍵的 `dict`，值為 `str`、strip 後非空、≤128 字元、不含 NUL，原字串保留不 trim，重複五元鍵拒絕。series 清單必須由呼叫端預先宣告，**不從 records（尤其未來資料）推導股票池**；未宣告 series 的資料可存在但不進特徵。不同幣別／口徑／單位是不同 series，互不混用。
- `lags`：非空 list/tuple，元素為非 bool 的 `int`，0..120，不得重複；輸出依遞增排序。
- 規模上限（**僅為本輪合成驗收範圍**，不代表完整市場規模能力）：records ≤ 10000、decisions 1..500、`len(records)×len(decisions) ≤ 500000`、`len(series)×len(decisions)×len(lags) ≤ 200000`。這些型別與界限檢查在呼叫 validator 之前完成。
- 所有 `record.value`（包含之後會被隔離或不屬任何 series 的列）必須是內建 `int`/`float`（非 bool），且可轉成有限 float；超出 float 範圍的 int 拒絕。負數與 0 允許。

錯誤一律拋出 `InputError`（`ValueError` 子類別），訊息固定、不回顯輸入文字；validator 的 `ValueError`／`OverflowError` 轉成同一則固定訊息且不保留 exception context。其他非預期程式錯誤會原樣拋出，不會被當成正常缺值。

## 數值

operand 值明確轉成 IEEE-754 binary64（`float`）後才相除；這不是實數精確計算，極大 int 會被捨入，下溢為 0 依 binary64 語意保留（含帶號零）。成功時另附 `value_float64_hex`（`float.hex()`）。

缺值狀態判定順序：

1. `no_available_period`：無 anchor
2. `period_out_of_range`：月份減法早於 0001-01（不使用 0000 年）
3. `numerator_missing`
4. `denominator_missing`
5. `zero_denominator`（含 `-0.0`）
6. `nonfinite_ratio`（例如溢位成無限大）
7. 否則 `ok`

缺值時 `value=None`，輸出不含 NaN/Infinity，可用 `json.dumps(..., allow_nan=False)` 序列化。

## 輸出

頂層：`schema='revenue-momentum-events/1'`、`signal_only=True`、`evidence_independently_verified=False`、`mode`、`delay_seconds`（validator 回傳值）、`anchor_policy`、`lags`、`series`（排序後的新 dict）、`rows`、`offline_quality`。

- `rows` 依決策順序、每個決策內依五元鍵排序；每個決策都含全部宣告的 series。每列含 `decision_at`（validator UTC 字串）、`series`、`anchor_period_month`、`features`。
- 每個 feature 含 `lag, numerator_month, denominator_month, status, value, value_float64_hex, numerator, denominator, feature_available_at`。存在的 operand 保留 lineage：`period_month, revision_id, revision_seq, value_float64, value_float64_hex, available_at, availability_basis, revision_history_complete`；缺失或越界則為 `None`。
- `feature_available_at` 只在 `ok` 時提供，為兩個 operand `available_at` 中依**解析後 UTC 時刻**較晚者（不比較字串），保留 validator 原字串格式。
- 回傳物件全部新建，不與輸入或其他呼叫共享可變物件；輸入不被修改。

## 重要限制

- **來源證據未驗證**：`publication_verified`、`first_seen_verified` 等旗標是呼叫端宣告，本工具與 validator 都沒有外部核實，因此 `evidence_independently_verified` 恆為 `False`。
- **`offline_quality` 不是 PIT 特徵**：其 `scope='whole_input_not_historical_feature'`，隔離筆數是整份輸入的離線品質摘要；加入未來的隔離列可改變它，但不會改變較早的 rows，也不得當作決策當時可得的資訊使用。
- 月／雙週／週排程只是不同的決策時點集合；共同時點的 rows 完全相同，日期只決定觀察機會、不改月份 lag。不提供真實交易日曆、成交時點或 OHLC。
- 真實歷史公告／修訂來源、原模型 mom 欄的時點映射、其他欄位、重訓、標籤、持倉與成交都不在範圍內。驗收通過只代表組裝規則在合成事件上可重現；不能把現有資料庫加上假時間就標成 PIT。

## 測試

`test_sampling.py`（標準函式庫 `unittest`）以小型手造發布事件涵蓋 planning.md 的案例，例如：Jan=100、Feb=120、Mar=90 時 anchor 為 Mar，lag0=0.75、lag1=1.2；Jan 晚修訂為 120 後 lag1=1.0，但修訂前的時點仍為 1.2；截點相等不採用、+1 微秒採用；時區；日精度；延遲；system／回補；舊版本較晚到；缺月／跨年／0001 年；零、負零、負值、溢位與下溢；series 隔離；排序／不可變性；未來資料不影響過去；三種排程一致；先展開成週再 shift 的錯誤示範；以及在 validator 執行前的錯誤拒絕。

執行方式（在本目錄）：`python -m unittest test_sampling`。

驗收狀態：
- 主模組（`sampling.py`）已通過獨立驗收（八組 fixture、397 rows / 1189 features、128 個共同時點比較），本輪未修改 `sampling.py` 與 `validator.py`。
- 先前兩個環境 36 tests 中有三個 failure/error，原因在測試本身：`assert_rejected_before_run` 以 `None` 當預設值，使 `series=None`／`lags=None` 拒絕案例被換成有效值（改用唯一 sentinel）；未來資料測試中新增的 2024-04 有效資料與 setUp 中已隔離的 2024-04 revision1 重複 `revision_seq`/`revision_id`（改標為 revision2，屬不同版本，非自動 dedupe）。
- 本輪修正後的單元測試**尚未執行**，待 Codex 執行驗收；不宣稱全部測試通過。

固定 validator SHA256（由外層核對，本工具 import 時不讀檔）：`44d33e7a2cf87383a67425696855befd26856eb5f2e2d83ba31bb1b49900e710`

## Codex 後續驗收與儲存庫依賴

上述交付後已完成驗收：Python3.13.13／3.11.16各36項單元全部通過；八組合成輸入397列、1189項特徵與獨立參考逐位元一致，另檢查128組共同決策點、未來新增資料不改過去結果及週展開shift反例。證據（本機紀錄）。單元初次三處測試helper／fixture問題及修正紀錄保留，正式sampling.py未變。

本目錄不複製時間驗證器。呼叫端應先核對 `tools/temporal/validator.py` SHA-256 `44d33e7a2cf87383a67425696855befd26856eb5f2e2d83ba31bb1b49900e710`，再提供搜尋路徑；此模組不自行驗證依賴檔案。

```bash
PYTHONPATH=tools/temporal python -m unittest discover -s tools/revenue_sampling -p 'test_*.py' -v
```
