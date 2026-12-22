"""任意觀察日期的特徵取樣薄層（research_approx profile）。

只提供純函式 :func:`rebuild_at_dates`：沿用 pinned ``full_features``（以 ``ff`` 匯入）的
原始驗證、對齊、特徵公式與取樣 helper，先在「原始價格／營收列日曆」上算完特徵，
再以 ``_sample``（reindex method='ffill'）取到呼叫端指定的日期。

不是 ``ff.rebuild`` 的修改或 monkeypatch；不做 I/O、模型推論、網路存取；不修改輸入
或 ``ff`` 模組屬性。日期標記只是資料庫標記，不是公告／可用時間，也不是交易日。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Callable

import numpy as np
import pandas as pd

import full_features as ff

__all__ = [
    "FrequencyError",
    "rebuild_at_dates",
    "REPORT_SCHEMA",
    "PROFILE",
    "REPORT_STATUS",
    "MAX_SAMPLE_DATES",
    "MAX_OUTPUT_CELLS",
]

REPORT_SCHEMA = "frequency-feature-report/1"
PROFILE = "research_approx"
REPORT_STATUS = "computed_label_sampled_features"

MAX_SAMPLE_DATES = 2000
MAX_OUTPUT_CELLS = 50_000_000

_NOTES = (
    "research_approx profile: features are computed on the original source row calendars and then "
    "sampled at the requested date labels with the pinned ffill reindex; this is not a validated "
    "weekly/biweekly trading strategy",
    "base_context is the unchanged candidate monthly context (candidate start_date/universe/selection, "
    "revenue_shift=false, month_offset_days=0); it is a candidate reconstruction, not verified point-in-time",
    "relies on private helpers of the pinned full_features module found on the module search path; this "
    "module performs no hash verification of that dependency (the outer harness must pin and verify it)",
    "sample_labels are global calendar-level labels (last source calendar date <= requested date); they are "
    "not issuer-specific staleness or availability, and a cell may hold an older issuer value carried by ffill",
    "date labels are database labels, not publication/announcement times or trade dates; no point-in-time "
    "availability is claimed",
    "mom keeps its legacy meaning: lag in revenue source rows computed before sampling, never a weekly lag",
    "no model was run, no orders were simulated or executed, and no profitability, return or Sharpe claim is made",
)


class FrequencyError(ff.RebuildError):
    """research_approx profile 契約不符時拋出（亦是 ff.RebuildError）。"""


# ---------------------------------------------------------------------------
# 驗證
# ---------------------------------------------------------------------------


def _validate_profile(ctx: Any) -> None:
    if ctx.revenue_shift is not False:
        raise FrequencyError("research_approx profile supports only context.revenue_shift == False")
    offset = ctx.month_offset_days
    if type(offset) is not int or offset != 0:
        raise FrequencyError("research_approx profile supports only context.month_offset_days == 0")


def _validate_sample_dates(sample_dates: Any, ctx: Any) -> tuple:
    if type(sample_dates) is not list:
        raise FrequencyError("sample_dates must be a list")
    if not sample_dates:
        raise FrequencyError("sample_dates must not be empty")
    if len(sample_dates) > MAX_SAMPLE_DATES:
        raise FrequencyError(f"sample_dates has {len(sample_dates)} entries; at most {MAX_SAMPLE_DATES} allowed")
    parsed = [ff._parse_iso_date(value, f"sample_dates[{i}]") for i, value in enumerate(sample_dates)]
    if not all(a < b for a, b in zip(parsed, parsed[1:])):
        raise FrequencyError("sample_dates must be unique and strictly ascending")
    base = ctx.sample_index.to_numpy()
    lo, hi = base[0], base[-1]
    for value, day in zip(sample_dates, parsed):
        if day < ctx.start64:
            raise FrequencyError(f"sample date {value!r} is before context.start_date {ctx.start_date!r}")
        if day < lo or day > hi:
            raise FrequencyError(
                f"sample date {value!r} is outside the base context sample_dates range "
                f"[{ff._iso(lo)}, {ff._iso(hi)}]"
            )
    index = pd.DatetimeIndex(np.array(parsed, dtype="datetime64[ns]"))
    return [str(v) for v in sample_dates], index


def _require_ascending(index: pd.Index, what: str) -> None:
    """實際索引須唯一且遞增；空索引與單列視為遞增。拒絕而不排序。

    len <= 1 明確直接接受：從遞減索引切出的單列（例如 ``desc.iloc[:1]``）在 pinned
    pandas 上可能沿用 ``is_monotonic_increasing == False`` 的屬性，不能依賴該屬性。
    單列是否為「完整來源日曆」由 :func:`_require_source_calendar` 的相等檢查另外把關；
    兩列以上的重複或非單調索引仍一律拒絕。
    """
    if len(index) <= 1:
        return
    if not (index.is_unique and index.is_monotonic_increasing):
        raise FrequencyError(
            f"{what} index must be unique and ascending, got {ff._frame_info(index)['direction']}; "
            "descending/non-monotonic indexes are rejected, not sorted"
        )


def _require_source_calendar(index: pd.Index, df: pd.DataFrame, start64: np.datetime64, what: str) -> None:
    """建構後索引須等於已過濾來源日期的遞增唯一日曆。

    candidate_legacy 對單一（或完全相同）遞減索引不排序，ffill 會變成未來方向、
    [start_date:] 切片也可能只剩一列；這類情況在此被拒絕。單列索引會通過
    :func:`_require_ascending`，但若不等於完整的已過濾來源日曆，仍由下方相等檢查拒絕。
    """
    _require_ascending(index, f"{what} frame")
    dates = df["date"].to_numpy()
    expected = np.unique(dates[dates >= start64])
    if len(index) == 0 and len(expected) == 0:
        return
    if not index.equals(pd.DatetimeIndex(expected)):
        raise FrequencyError(
            f"{what} frame index ({ff._frame_info(index)['rows']} rows) is not the ascending unique filtered "
            f"source calendar ({len(expected)} rows); descending/truncated candidate indexes are rejected"
        )


def _require_feature_index(frame: pd.DataFrame, name: str) -> None:
    _require_ascending(frame.index, f"feature {name!r}")


# ---------------------------------------------------------------------------
# report 工具
# ---------------------------------------------------------------------------


def _plain_context(context: Mapping) -> dict:
    """已通過 ff 驗證的 context 之全新純 JSON 副本（保留原 key 順序）。"""
    out: dict = {}
    for key in context:
        value = context[key]
        if key == "claims":
            out[str(key)] = {str(k): False for k in value}
        elif type(value) is list:
            out[str(key)] = [str(x) for x in value]
        elif type(value) is str:
            out[str(key)] = str(value)
        else:  # bool / int（已驗證型別）
            out[str(key)] = value
    return out


def _calendar_info(index: pd.Index) -> dict:
    n = int(len(index))
    return {
        "count": n,
        "first": ff._iso(index[0]) if n else None,
        "last": ff._iso(index[-1]) if n else None,
    }


def _labels(index: pd.Index, request: np.ndarray) -> tuple:
    values = np.asarray(index.to_numpy(), dtype="datetime64[ns]")
    pos = np.searchsorted(values, request, side="right") - 1
    labels, ages = [], []
    for p, req in zip(pos, request):
        if p < 0:
            labels.append(None)
            ages.append(None)
        else:
            label = values[p]
            labels.append(ff._iso(label))
            ages.append(int((req - label) // np.timedelta64(1, "D")))
    return labels, ages


# ---------------------------------------------------------------------------
# 主函式
# ---------------------------------------------------------------------------


def rebuild_at_dates(
    prices: pd.DataFrame,
    revenues: pd.DataFrame,
    base_context: Mapping,
    feature_specs: list,
    sample_dates: list,
    indicator_factory: Callable | None = None,
) -> tuple:
    """回傳 (matrix, row_keys, feature_names, report)。不修改任何輸入。"""
    # 便宜的驗證全部在建構框架與呼叫 indicator_factory 之前
    ctx = ff._validate_context(base_context)
    _validate_profile(ctx)
    requested, request_index = _validate_sample_dates(sample_dates, ctx)
    specs = ff._validate_specs(feature_specs)

    selected = list(ctx.selected)
    n_dates, n_stocks, n_features = len(requested), len(selected), len(specs)
    cells = n_dates * n_stocks * n_features
    if cells > MAX_OUTPUT_CELLS:
        raise FrequencyError(f"output would have {cells} cells; at most {MAX_OUTPUT_CELLS} allowed")

    ff._validate_table(prices, ff.PRICE_COLUMNS, ff.PRICE_VALUE_COLUMNS, ("open",), "prices", ctx.universe_set)
    ff._validate_table(revenues, ff.REVENUE_COLUMNS, ff.REVENUE_VALUE_COLUMNS, ("rev",), "revenues", ctx.universe_set)

    injected = indicator_factory is not None
    if injected and not callable(indicator_factory):
        raise FrequencyError("indicator_factory must be callable or None")
    factory = indicator_factory if injected else ff.default_indicator_factory
    groups = ff._resolve_groups(specs, factory)

    # 價格（與 ff.rebuild 相同）
    price, _price_raw_rows, price_filtered_rows = ff._build_frames(prices, ff.PRICE_VALUE_COLUMNS, ctx)
    if price_filtered_rows == 0:
        raise ff.RebuildError("no price rows remain after filtering date >= start_date")
    close_index = price["close"].index
    for col, frame in price.items():
        if not frame.index.equals(close_index):
            raise ff.RebuildError(f"price column {col!r} date index differs from close")
    _require_source_calendar(close_index, prices, ctx.start64, "prices")

    # 營收（profile 已限定 revenue_shift=False、offset=0；保留 ff 的 set_axis 步驟）
    rev_frames, _rev_raw_rows, _rev_filtered_rows = ff._build_frames(revenues, ff.REVENUE_VALUE_COLUMNS, ctx)
    rev = rev_frames["rev"]
    try:
        rev = rev.set_axis(rev.index + pd.Timedelta(days=ctx.month_offset_days), axis=0)
    except (OverflowError, ValueError) as exc:  # pragma: no cover - offset 固定為 0
        raise ff.RebuildError("month_offset_days overflows the revenue calendar") from exc
    _require_source_calendar(rev.index, revenues, ctx.start64, "revenues")
    missing = ctx.sample_index[~ctx.sample_index.isin(rev.index)]
    if len(missing):
        raise ff.RebuildError(
            f"sample_dates not in shifted revenue calendar: {[ff._iso(t) for t in missing[:5]]}"
        )

    # 計算：先在原始列日曆上算特徵，再取樣到 requested 日期
    matrix = np.empty((n_dates * n_stocks, n_features), dtype=np.float64)

    last_use = {}
    for j, spec in enumerate(specs):
        if spec.key is not None:
            last_use[spec.key] = j
    ta_cache: dict = {}
    ta_errors: list = []
    ta_state = {"inputs": None}

    def ta_outputs(key: tuple) -> dict:
        if key not in ta_cache:
            if ta_state["inputs"] is None:
                ta_state["inputs"] = {k: price[k].ffill() for k in ff.TA_INPUT_KEYS}
            ta_cache[key] = ff._run_group(
                groups[key], ta_state["inputs"], close_index, selected, ctx.start_date, ta_errors
            )
        return ta_cache[key]

    feature_stats = []
    for j, spec in enumerate(specs):
        frame = ff._feature_frame(spec, price, rev, ta_outputs)
        _require_feature_index(frame, spec.name)
        column = ff._sample(frame, request_index, spec.name, selected)
        if column.shape != (n_dates * n_stocks,):
            raise ff.RebuildError(f"feature {spec.name!r}: sampled shape mismatch")
        matrix[:, j] = column
        feature_stats.append(
            {
                "name": spec.name,
                "family": spec.family,
                "finite": int(np.isfinite(column).sum()),
                "nan": int(np.isnan(column).sum()),
                "posinf": int(np.isposinf(column).sum()),
                "neginf": int(np.isneginf(column).sum()),
            }
        )
        del frame
        if spec.key is not None and last_use[spec.key] == j:
            ta_cache.pop(spec.key, None)

    row_keys = [(d, s) for d in requested for s in selected]
    feature_names = [spec.name for spec in specs]

    request_values = request_index.to_numpy()
    price_labels, price_ages = _labels(close_index, request_values)
    rev_labels, rev_ages = _labels(rev.index, request_values)
    sample_labels = [
        {
            "sample_date": d,
            "price_label": pl,
            "revenue_label": rl,
            "price_label_age_days": pa,
            "revenue_label_age_days": ra,
        }
        for d, pl, rl, pa, ra in zip(requested, price_labels, rev_labels, price_ages, rev_ages)
    ]

    report = {
        "schema": REPORT_SCHEMA,
        "profile": PROFILE,
        "status": REPORT_STATUS,
        "runtime": ff._runtime(injected),
        "base_context": _plain_context(base_context),
        "sample_dates": list(requested),
        "shape": {
            "rows": n_dates * n_stocks,
            "columns": n_features,
            "sample_dates": n_dates,
            "selected_stocks": n_stocks,
        },
        "feature_names": list(feature_names),
        "feature_stats": feature_stats,
        "source_calendars": {
            "prices": _calendar_info(close_index),
            "revenues": _calendar_info(rev.index),
        },
        "sample_labels": sample_labels,
        "ta": {
            "group_count": len(groups),
            "call_count": int(sum(g["calls"] for g in groups.values())),
            "error_count": len(ta_errors),
            "errors": ta_errors,
        },
        "claims": {
            "point_in_time_verified": False,
            "cache_provenance_verified": False,
            "execution_backtest_performed": False,
            "training_out_of_sample_verified": False,
        },
        "notes": list(_NOTES),
    }
    try:
        json.dumps(report, allow_nan=False)
    except (TypeError, ValueError) as exc:  # pragma: no cover - 防禦
        raise FrequencyError("report is not strict-JSON serializable") from exc
    return matrix, row_keys, feature_names, report
