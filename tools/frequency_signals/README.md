# 任意觀察日期特徵取樣薄層（`frequency.py`，research_approx）

對應 Issue #7 的本機規劃（見 `planning.md`）。在**不修改** pinned `full_features.py` 與原月頻入口的前提下，新增一個薄層，讓同一套 115 欄公式可以在月／雙週／週等任意觀察日期取樣，供固定模型的訊號分布診斷使用。

> **測試狀態：`test_frequency.py` 尚未執行。** 本次交付依規則只以 Read/Write/Edit 撰寫，未跑任何指令或測試；在 Codex 於固定乾淨容器執行並核對之前，不得視為通過。

## API

```python
import frequency

matrix, row_keys, feature_names, report = frequency.rebuild_at_dates(
    prices, revenues, base_context, feature_specs, sample_dates, indicator_factory=None
)
```

- `prices`、`revenues`、`feature_specs`、`indicator_factory`：schema 與 `full_features.rebuild` 完全相同（以 `ff._validate_table`、`ff._validate_specs` 驗證）。
- `base_context`：**原封不動**的原月頻 context（`full-feature-context/1`），以 `ff._validate_context` 驗證；不為了繞過驗證而修改它。
- `sample_dates`：新增的唯一輸入，觀察日期清單（見下）。
- 回傳：`matrix` 為 `np.float64`，形狀 `(len(sample_dates) × len(selected_stocks), len(feature_specs))`；列順序為「日期為主、selected_stocks 順序為次」；`feature_names` 依 spec 順序。
- 錯誤一律拋出 `frequency.FrequencyError` 或 `ff.RebuildError`（前者是後者的子類別）。

這是全新的 profile 函式，不是 `ff.rebuild` 的修改或 monkeypatch，也不會更動 `ff` 的任何全域屬性；不做 I/O、模型推論或網路存取，不修改任何輸入。

## 支援的固定 profile

只支援：

- `revenue_shift == False`
- `month_offset_days == 0`（必須正好是 `int` 0）

其他設定在建構框架與呼叫 `indicator_factory` 之前即被拒絕。`mode`（`candidate_legacy`／`ascending`）透過原驗證器接受，但建構後的**實際**價格與營收索引必須唯一遞增，且等於已過濾來源日期的遞增日曆；遞減／非單調（例如單一股票在 `candidate_legacy` 下未排序、`[start_date:]` 切片後只剩一列）一律拒絕，不會偷偷排序或改變計算語意。每個特徵 frame 在取樣前也會再檢查索引方向。

索引方向檢查（`_require_ascending`）對**空索引與單列索引明確直接接受**，不依賴 pandas 的 `is_monotonic_increasing`：從遞減索引切出的單列（例如 `desc.iloc[:1]`）在 pinned pandas 2.2.3 上可能沿用 `False` 的屬性。兩列以上的重複或非單調索引仍拒絕。單列放行**不會**放寬來源檢查：`_require_source_calendar` 的「等於完整已過濾來源日曆」相等檢查保留不變，因此遞減 candidate 索引經 `[start_date:]` 截成一列時仍被拒絕；只有來源本身恰好只有一個日期時，單列才會被接受。此修正只影響驗證，不改變任何數值輸出。

原月頻 context 相容性：`base_context.sample_dates` 仍須全部存在於原（未平移）營收日曆中，與 `ff.rebuild` 相同。

## `sample_dates` 規則

- 必須是非空 `list`，最多 2000 個；元素必須是精確的 `str`（不接受子類別、`bool`、`Timestamp`、`date`），格式 `YYYY-MM-DD`，以 `ff._parse_iso_date` 解析；不接受時分秒或時區字串。
- 唯一且嚴格遞增（拒絕重複與反向）。
- 每個日期 `>= base_context.start_date`，且落在 `base_context.sample_dates` 首末日（含）之間。
- 輸出大小上限：`len(sample_dates) × len(selected_stocks) × len(feature_specs) <= 50,000,000`。
- 以上全部在建構框架與呼叫 `indicator_factory` 之前檢查。

## 計算語意（與 `ff.rebuild` 相同）

1. 原始表驗證、`_build_frames`（價格對齊／ffill、volume ÷ 1000、`start_date` 過濾與切片）、`_resolve_groups`、`_run_group`、`_feature_frame`、`_sample` 皆直接沿用 pinned helper。
2. TA 輸入為 `price[k].ffill()` 的**完整**來源歷史（不依週頻裁切），群組共用與 `last_use` 釋放順序同 `ff.rebuild`。
3. **一律先在原始價格／營收列日曆上算完特徵，再**以 `_sample(frame, requested_dates)`（`reindex(method="ffill")`）取樣：非來源日期（週末等）取最後一個 `<=` 該日的列；早於第一個來源列則為 NaN。
4. 不做額外補值；NaN、±inf、`-0.0` 與 NaN 位元樣式經由 helper 原樣保留。月頻日期上的輸出應與 `ff.rebuild` 逐位元相同（測試涵蓋，但尚未執行）。

### `mom` 的意義

`mom{n} = (rev / rev.shift(1)).shift(n)` 仍在**原營收月份序列**上計算後才取樣，n 是「營收來源列數」的 lag（沿用舊模型的 legacy 意義），**絕不會**變成週數 lag；不會先把原始營收週頻 reindex。這也與先前「合成營收事件 profile」中依嚴格時間規則定義的營收特徵**不同**，兩者不可混用比較。

## report

嚴格 JSON（`allow_nan=False`）可序列化，頂層 key 固定：

`schema`（`frequency-feature-report/1`）、`profile`（`research_approx`）、`status`（`computed_label_sampled_features`）、`runtime`（`ff._runtime`）、`base_context`（原 context 的全新純 JSON 深複本）、`sample_dates`、`shape`、`feature_names`、`feature_stats`（finite／nan／posinf／neginf）、`source_calendars`（價格／營收日曆 count、first、last）、`sample_labels`、`ta`（group_count、call_count、error_count、errors）、`claims`（四項皆 `False`）、`notes`。

### `sample_labels` 只是日曆層級標記

每個請求日期給出 `price_label`／`revenue_label`：**全域共用來源日曆**中最後一個 `<=` 請求日期的日期，以及相差天數；若沒有則為 `None`。

- 這**不是**個股層級的資料陳舊度或可用性：全域日曆可能因其他股票（甚至非 selected 股票）有一列而更新，但某檔股票的值仍可能是 ffill 帶下來的舊值。
- 日期標記是資料庫標記，**不是**公告／可用時間，也不是交易日或可成交時點；沒有真實公告時間，不宣稱 point-in-time。

## 依賴與版本

- 本模組以 `import full_features as ff` 透過**模組搜尋路徑**載入依賴，並使用其**私有** helper（`_validate_context`、`_build_frames`、`_sample` 等）；這些介面只對 pinned 版本成立。
- 模組內**沒有**自動 hash 驗證；`full_features.py` 與本模組的 hash、Python／numpy／pandas／TA-Lib 版本須由外層 harness 在固定容器中鎖定並核對。`report.runtime` 只記錄版本，不是驗證。
- 不更動任何 pinned 依賴。

## 限制

- 原月頻固定 context（候選 `start_date`、來源股票池、選定股票、`revenue_shift=false`、`month_offset_days=0`）完全不變；它本身是候選重建，未驗證 PIT。
- 增加觀察次數不等於增加獨立樣本；固定股票池仍可能有存活偏誤；價格長期 ffill、舊營收標記與交易限制仍在。
- 原月頻模型用於週頻只是分布變動診斷；本模組不執行模型、不模擬或執行交易、不計算報酬或 Sharpe，**不做任何獲利能力宣稱**。

## 測試

`test_frequency.py`（unittest，合成小資料）涵蓋：bias／acc／rsv 與月營收 mom 在週頻日期的手算值、月頻日期與 `ff.rebuild` 逐位元比對（含 NaN 位元與 `-0.0`）、mom1 不變成週 lag、週末取前一列、早於來源首日為 NaN／`None` label、缺值與 inf 保留、selected 順序、空來源錯誤、context／profile／日期／cell 上限於建構前拒絕、遞減單一 candidate 索引拒絕與遞增 fixture 接受、特徵索引方向檢查（含切自遞減索引的單列接受——`iloc` 切片與以明確 `pd.Timestamp("2024-01-05")` 端點的 label 切片，並斷言該切片恰為 01-05 單列；多列遞減切片仍拒絕）、完整來源日曆相等檢查仍拒絕被截斷的單列、真實 TA-Lib（可用時）與 fake factory 的 SMA／STOCH 群組共用、TA 輸入為完整來源日曆、聯集／子集／前綴一致性、輸入與 `ff` 模組不被修改。

執行方式（交由 Codex 驗收）：

```bash
python -m unittest test_frequency -v
```

**再次說明：以上測試尚未執行，結果未知。**

## Codex 後續驗收

Claude交付後，固定Python3.11.16／pandas2.2.3／TA-Lib0.6.8容器中29項單元通過。201656×115特徵與獨立原碼參考逐位元一致，60465筆固定JSON模型預測及排名另有獨立覆核；原月頻五項基準完全相同。初稿與修正版13個完整資料輸出hash不變。單列索引旗標與字串切片fixture問題、修正及原失敗日誌均保留。完整證據（本機紀錄）。

依賴不複製到本目錄；從儲存庫根目錄測試可用 `PYTHONPATH=tools/full_features python -m unittest discover -s tools/frequency_signals -p 'test_*.py' -v`。實際驗收固定乾淨容器，外層先核對full_features SHA-256。
