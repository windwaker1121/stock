# full_features：全特徵純計算模組（候選版）

> **狀態：26項測試通過；真實快照兩次重建的矩陣、鍵序、欄序與報告逐位元一致，115欄與獨立新版參考完全一致。**
> 產出狀態固定為 `rebuilt_candidate_pit_unverified`；point-in-time 與快取來源皆**未驗證**。

## 交付檔案

| 檔案 | 內容 |
| --- | --- |
| `full_features.py` | 純函式模組：`rebuild()`、`RebuildError`、`default_indicator_factory()`；沒有 CLI／IO／模型／策略時間觸發／爬蟲 |
| `test_full_features.py` | 26個合成與設定回歸測試，在固定完整環境全數通過、無跳過 |
| `README.md` | 本文件 |

驗收環境：Python 3.11.16、NumPy 1.26.4、pandas 2.2.3、TA-Lib wrapper 0.6.8／C 0.6.4。完整映像與結果見驗收證據（本機紀錄）。

## API

```python
matrix, row_keys, feature_names, report = rebuild(prices, revenues, context, feature_specs, indicator_factory=None)
```

- `matrix`：native float64、C-order，shape=`(len(sample_dates)*len(selected_stocks), len(feature_specs))`；row 以日期為外層、`selected_stocks` 給定順序為內層；column 依 `feature_specs` 順序。
- `row_keys`：`[(sample_date_str, stock_id), ...]`，與 matrix row 一一對應。
- `feature_names`：spec 的 `name`，依序。
- `report`：純 JSON（已在函式內以 `json.dumps(allow_nan=False)` 自檢），不含現在時間、絕對路徑或原始值樣本。
- 任何輸入／設定／契約錯誤都拋 `RebuildError`（`ValueError` 子類別）。

## 計算契約摘要

1. **驗證**（向量化）：欄位名稱與順序、dtype（`stock_id` object 且全為 str、`date` 無時區 `datetime64[ns]` 且為午夜、數值 float64）、`open`／`rev` 不可 NaN、stock_id 升冪連續 block、每股日期嚴格降冪（含重複鍵檢查）、raw 表股票必須在 `source_universe`。其他 NaN／inf 原樣保留。不修改輸入。
2. **對齊**：先過濾 `date >= start_date`；對 `source_universe` 每檔建 Series（無資料者為空 DatetimeIndex 的 float64 Series）→ `pd.DataFrame(dict_of_series)` 取跨股聯集 →（僅 `ascending` 模式）`sort_index()` → `.ffill()` → `.loc[start_date:]` → 選 `selected_stocks`。未先縮減到 selected。所有價格欄 index 必須相同。
3. **volume ÷ 1000**（股→千股），其他價格／估值不換單位；記錄於 `report.volume_scaling`。
4. **營收**：同樣規則建月度 frame；`revenue_shift=True` 時 `shift(-1)` 後 `.ffill()`；最後 `index + Timedelta(days=month_offset_days)`。`sample_dates` 必須是平移後營收日曆的子集，否則拒絕。完整日曆記於 `report.revenue_calendar`，並明示日期標記**不是**公告時間。
5. **family**：`acc`、`bias`、`rsv`（bare=5，常數窗格保持 NaN）、`mom`（index 位移，不是日曆月份）、`valuation`（pe/pn/dy 直接取對齊後欄位，無當日重估）、`lagged_price`（`shift(1)`）、`sma`（TA `SMA`，timeperiod 必須等於名稱期數）、`kd`（`STOCH` 的 slowk−slowd，`kd<n>` 先各自 rolling mean）、`talib`（依 spec 的 function／parameters／單一 output，不從名稱猜函式）。
6. **TA**：依 `(function, parameters)` 分組，每組 factory 只呼叫一次，完整輸出共用（例如 STOCH 同時供 `STOCHslowk`、`STOCHslowd`、`kd`）；組在最後一次使用後即釋放。輸入為預先 `.ffill()` 的 open/high/low/close/volume（每檔一個 Series，Series 的 `name` 為 stock_id），使用完整對齊歷史，不以 ndays=300 或 lookback 裁切。
   - 每檔 callable 拋 `Exception` → 該檔所有輸出填 NaN，記錄 function／parameters／stock_id／例外類別；`KeyboardInterrupt`／`SystemExit` 不攔截。
   - callable 成功但輸出數量／shape 不符、或 dtype 非整數／浮點（含 bool、object）→ `RebuildError`，不會當成輸入失敗。正常輸出一律轉 float64。
   - TA 輸出 frame（含供 kd 的 STOCH）依來源再做 `[start_date:]` 切片。
7. **取樣**：每個特徵 `frame.reindex(DatetimeIndex(sample_dates), method='ffill')`，不排序、不修補非單調索引（失敗即 `RebuildError`）；逐特徵寫入矩陣，不保留所有每日 DataFrame。

### 預設 TA factory（`talib.abstract.Function`）

- TA-Lib compatibility與所有unstable periods必須為預設0；不符時拒絕，不自行修改程序全域狀態。報告記錄C版本與全域設定。
- 函式必須在 `talib.get_functions()`；`parameters` 的 key 集合必須**完全等於**該函式預設參數，型別須吻合（預設 int → int；預設 float → 有限 float），值可覆蓋（例如 SMA timeperiod）。
- 所需輸入序列必須屬於 open/high/low/close/volume。
- `set_parameters` 後參數必須被保留；再以 64 列合成資料**探測呼叫一次**，使 TA-Lib 的參數範圍錯誤（例如 SMA timeperiod=1）成為 `RebuildError`，而不是在每檔股票被當作輸入失敗填 NaN。
- callable 內部把 Series 轉成連續 float64 ndarray 後呼叫 `Function.run(dict)`。

### 注入 factory

`factory(function, parameters) -> (output_names: list[str], callable(inputs))`；單輸出回傳 ndarray／Series，多輸出依 `output_names` 順序回傳 list／tuple。注入時不做 TA-Lib 定義比對，`runtime.talib` 記為 `"injected"`。

## 限制與誠實聲明

- **實測範圍**：8,688,120價格列與454,510營收列，39,888×115輸出；一次計算約11秒，含讀取／hash約22秒，程序峰值RSS約3.9GiB。這是本機固定資料的量測，不是資源上限保證。
- **非來源證明**：`all_requested_features_computed=true` 只表示每個 spec 欄位都由原始價格／營收計算完成；`point_in_time_verified`、`cache_provenance_verified` 恆為 `false`。
- **PIT**：營收日期標記被當作日曆鍵使用，不是公告時間；`revenue_shift=False`、`month_offset_days=0` 的實際設定是否符合可得時間，本模組無法判斷。
- **倒序／legacy**：`candidate_legacy` 不顯式排序。若各股 index 完全相同且為降冪，pandas 的聯集不會排序，後續 ffill／`[start_date:]`／`reindex(method='ffill')` 的結果取決於目前 pandas 行為；此處只是目前 pandas 上的候選，**不宣稱**與舊版在所有倒序情況等價（真實資料預期為升冪聯集）。
- TA 例外類別只記 `type(exc).__name__`，不記訊息內容。

## 驗收與待辦

原始Claude交付24項測試有1個fixture錯誤：營收只有單一非空股票，聯集仍為降冪，不能假設兩模式相同。審查修正fixture並加上降冪切片拒絕、TA全域設定防護，共26項通過。未改特徵算式。

50組TA設定、55,400次真實股票呼叫、0次例外；全NaN股票在新版TA可回傳數值或NaN，不能只靠例外判定有效性。115欄對新版純來源參考全部bit一致；對舊環境存在已量化版本差異，不能宣稱普遍等價。固定模型這批分數與選股相同。

此模組只有純函式API；原始CSV載入、hash、固定容器及模型串接目前記錄在本機驗收腳本，統一操作入口為下一階段。公開發布、原始策略、爬蟲、訓練與交易均未執行。
