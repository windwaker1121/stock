"""全特徵純計算模組（候選重建，未驗證 point-in-time）。

只提供純函式 :func:`rebuild`：輸入原始價格／營收 DataFrame、context 與 feature
specs，輸出 float64 矩陣、row keys、feature names 與可 JSON 序列化的 report。
沒有 CLI、IO、模型、策略時間觸發或網路存取；不讀任何快取值。
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import platform
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable

import numpy as np
import pandas as pd

__all__ = [
    "RebuildError",
    "rebuild",
    "default_indicator_factory",
    "CONTEXT_SCHEMA",
    "REPORT_SCHEMA",
    "REPORT_STATUS",
    "PRICE_COLUMNS",
    "REVENUE_COLUMNS",
    "FAMILIES",
    "VOLUME_DIVISOR",
]

CONTEXT_SCHEMA = "full-feature-context/1"
REPORT_SCHEMA = "full-feature-rebuild/1"
REPORT_STATUS = "rebuilt_candidate_pit_unverified"

PRICE_COLUMNS = ("stock_id", "date", "open", "close", "high", "low", "volume", "pe", "pn", "dy")
PRICE_VALUE_COLUMNS = PRICE_COLUMNS[2:]
REVENUE_COLUMNS = ("stock_id", "date", "rev")
REVENUE_VALUE_COLUMNS = ("rev",)

MODES = ("candidate_legacy", "ascending")
FAMILIES = ("acc", "bias", "rsv", "sma", "kd", "mom", "valuation", "lagged_price", "talib")
TALIB_FAMILIES = frozenset({"sma", "kd", "talib"})
VALUATION_NAMES = ("pe", "pn", "dy")
LAGGED_PRICE_COLUMNS = {"OPEN": "open", "CLOSE": "close", "HIGH": "high", "LOW": "low", "VOLUME": "volume"}
TA_INPUT_KEYS = ("open", "high", "low", "close", "volume")
TALIB_BLOCK_KEYS = frozenset({"function", "outputs", "parameters", "lookback"})

VOLUME_DIVISOR = 1000.0
BARE_RSV_PERIOD = 5

_CONTEXT_KEYS = frozenset(
    {
        "schema",
        "start_date",
        "mode",
        "source_universe",
        "selected_stocks",
        "sample_dates",
        "revenue_shift",
        "month_offset_days",
        "claims",
    }
)
_CLAIM_KEYS = frozenset({"point_in_time_verified", "cache_provenance_verified"})

_NS_PER_DAY = 86_400_000_000_000
_ISO_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FUNCTION_RE = re.compile(r"[A-Z][A-Z0-9_]*")
# 午夜 Timestamp 可用 ns 表示的範圍（Timestamp.min=1677-09-21 00:12:43…, max=2262-04-11 23:47:16…）
_MIN_DATE = _dt.date(1677, 9, 22)
_MAX_DATE = _dt.date(2262, 4, 11)
_MAX_OFFSET_DAYS = 36_500
_MAX_PERIOD = 100_000
_PROBE_LENGTH = 64

_PERIOD_PATTERNS = {
    "acc": (re.compile(r"acc([1-9][0-9]*)"), False),
    "bias": (re.compile(r"bias([1-9][0-9]*)"), False),
    "rsv": (re.compile(r"rsv([1-9][0-9]*)?"), True),
    "sma": (re.compile(r"sma([1-9][0-9]*)"), False),
    "kd": (re.compile(r"kd([1-9][0-9]*)?"), True),
    "mom": (re.compile(r"mom([1-9][0-9]*)"), False),
}


class RebuildError(ValueError):
    """輸入、設定或計算契約不符時拋出。"""


# ---------------------------------------------------------------------------
# 基本工具
# ---------------------------------------------------------------------------


def _parse_iso_date(value: Any, what: str) -> np.datetime64:
    if type(value) is not str or _ISO_RE.fullmatch(value) is None:
        raise RebuildError(f"{what} must be a 'YYYY-MM-DD' string, got {value!r}")
    try:
        day = _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise RebuildError(f"{what} is not a valid date: {value!r}") from exc
    if not (_MIN_DATE <= day <= _MAX_DATE):
        raise RebuildError(f"{what} is outside the datetime64[ns] range: {value!r}")
    return np.datetime64(value, "ns")


def _iso(ts: Any) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_param_value(value: Any) -> bool:
    if type(value) is int:
        return True
    return type(value) is float and math.isfinite(value)


def _frame_info(index: pd.Index) -> dict:
    n = len(index)
    if n == 0:
        direction = "empty"
    elif n == 1:
        direction = "single"
    elif index.is_unique and index.is_monotonic_increasing:
        direction = "ascending"
    elif index.is_unique and index.is_monotonic_decreasing:
        direction = "descending"
    else:
        direction = "non_monotonic"
    return {
        "rows": int(n),
        "direction": direction,
        "first": _iso(index[0]) if n else None,
        "last": _iso(index[-1]) if n else None,
    }


def _slice_from(frame: pd.DataFrame, start_date: str) -> pd.DataFrame:
    """來源行為：frame[start_date:] 的字串標籤切片（不排序、不修補）。"""
    try:
        return frame.loc[start_date:]
    except (KeyError, TypeError, ValueError) as exc:
        raise RebuildError(
            f"label slice [{start_date}:] failed on a {_frame_info(frame.index)['direction']} index: "
            f"{type(exc).__name__}"
        ) from exc


# ---------------------------------------------------------------------------
# context 驗證
# ---------------------------------------------------------------------------


def _validate_str_list(value: Any, what: str) -> list:
    if type(value) is not list:
        raise RebuildError(f"context.{what} must be a list")
    for item in value:
        if type(item) is not str or item == "":
            raise RebuildError(f"context.{what} must contain non-empty str only")
    return list(value)


def _validate_context(context: Any) -> SimpleNamespace:
    if not isinstance(context, Mapping):
        raise RebuildError("context must be a mapping")
    keys = set(context)
    if keys != _CONTEXT_KEYS:
        missing = sorted(_CONTEXT_KEYS - keys)
        extra = sorted(str(k) for k in keys - _CONTEXT_KEYS)
        raise RebuildError(f"context keys mismatch: missing={missing} extra={extra}")
    if context["schema"] != CONTEXT_SCHEMA or type(context["schema"]) is not str:
        raise RebuildError(f"context.schema must be {CONTEXT_SCHEMA!r}")

    start_date = context["start_date"]
    start64 = _parse_iso_date(start_date, "context.start_date")

    mode = context["mode"]
    if type(mode) is not str or mode not in MODES:
        raise RebuildError(f"context.mode must be one of {MODES}, got {mode!r}")

    universe = _validate_str_list(context["source_universe"], "source_universe")
    if not universe:
        raise RebuildError("context.source_universe must not be empty")
    if not all(a < b for a, b in zip(universe, universe[1:])):
        raise RebuildError("context.source_universe must be unique and strictly ascending")

    selected = _validate_str_list(context["selected_stocks"], "selected_stocks")
    if not selected:
        raise RebuildError("context.selected_stocks must not be empty")
    if len(set(selected)) != len(selected):
        raise RebuildError("context.selected_stocks must be unique")
    universe_set = set(universe)
    outside = [s for s in selected if s not in universe_set]
    if outside:
        raise RebuildError(f"selected_stocks not in source_universe: {outside[:5]}")

    sample_raw = context["sample_dates"]
    if type(sample_raw) is not list or not sample_raw:
        raise RebuildError("context.sample_dates must be a non-empty list")
    sample64 = [_parse_iso_date(v, "context.sample_dates[]") for v in sample_raw]
    if not all(a < b for a, b in zip(sample64, sample64[1:])):
        raise RebuildError("context.sample_dates must be unique and strictly ascending")
    if start64 > sample64[-1]:
        raise RebuildError("context.start_date must be <= the last sample date")

    revenue_shift = context["revenue_shift"]
    if type(revenue_shift) is not bool:
        raise RebuildError("context.revenue_shift must be bool")
    offset = context["month_offset_days"]
    if not _is_int(offset):
        raise RebuildError("context.month_offset_days must be int (bool not allowed)")
    if abs(offset) > _MAX_OFFSET_DAYS:
        raise RebuildError("context.month_offset_days is out of range")

    claims = context["claims"]
    if not isinstance(claims, Mapping) or set(claims) != _CLAIM_KEYS:
        raise RebuildError(f"context.claims must have exactly keys {sorted(_CLAIM_KEYS)}")
    for key in sorted(_CLAIM_KEYS):
        if claims[key] is not False:
            raise RebuildError(f"context.claims.{key} must be False")

    return SimpleNamespace(
        start_date=start_date,
        start64=start64,
        mode=mode,
        universe=universe,
        universe_set=universe_set,
        selected=selected,
        sample_dates=list(sample_raw),
        sample_index=pd.DatetimeIndex(np.array(sample64, dtype="datetime64[ns]")),
        revenue_shift=revenue_shift,
        month_offset_days=offset,
    )


# ---------------------------------------------------------------------------
# 原始表驗證（向量化，不逐列 Python 迴圈）
# ---------------------------------------------------------------------------


def _validate_table(
    df: Any,
    columns: tuple,
    value_columns: tuple,
    nan_forbidden: tuple,
    label: str,
    universe_set: set,
) -> None:
    if not isinstance(df, pd.DataFrame):
        raise RebuildError(f"{label} must be a pandas DataFrame")
    if list(df.columns) != list(columns):
        raise RebuildError(f"{label} columns must be exactly {list(columns)}")
    n = len(df)

    sid = df["stock_id"]
    if sid.dtype != np.dtype(object):
        raise RebuildError(f"{label}.stock_id must be object dtype holding str")
    if n and pd.api.types.infer_dtype(sid, skipna=False) != "string":
        raise RebuildError(f"{label}.stock_id must be non-null str values")

    date = df["date"]
    if date.dtype != np.dtype("datetime64[ns]"):
        raise RebuildError(f"{label}.date must be tz-naive datetime64[ns], got {date.dtype}")
    dvals = date.to_numpy()
    i8 = dvals.view("i8")
    if n and np.isnat(dvals).any():
        raise RebuildError(f"{label}.date contains NaT")
    if n and (np.remainder(i8, _NS_PER_DAY) != 0).any():
        raise RebuildError(f"{label}.date must be midnight timestamps")

    for col in value_columns:
        if df[col].dtype != np.dtype(np.float64):
            raise RebuildError(f"{label}.{col} must be float64, got {df[col].dtype}")
    for col in nan_forbidden:
        if n and np.isnan(df[col].to_numpy()).any():
            raise RebuildError(f"{label}.{col} must not contain NaN")

    sid_arr = sid.to_numpy(dtype=object)
    if n > 1:
        prev, nxt = sid_arr[:-1], sid_arr[1:]
        if np.less(nxt, prev).astype(bool).any():
            raise RebuildError(f"{label}.stock_id must be ascending contiguous blocks")
        same = np.equal(nxt, prev).astype(bool)
        if (same & (i8[1:] == i8[:-1])).any():
            raise RebuildError(f"{label} has duplicate (stock_id, date) keys")
        if (same & (i8[1:] > i8[:-1])).any():
            raise RebuildError(f"{label} dates must be strictly descending within each stock")

    if n:
        unknown = sorted(set(pd.unique(sid_arr)) - universe_set)
        if unknown:
            raise RebuildError(f"{label} has stock_id not in source_universe: {unknown[:5]}")


# ---------------------------------------------------------------------------
# feature spec 驗證
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Spec:
    name: str
    family: str
    period: int | None
    talib: dict | None
    key: tuple | None


def _group_key(function: str, parameters: dict) -> tuple:
    return (function, tuple(sorted((k, type(v).__name__, v) for k, v in parameters.items())))


def _validate_talib_block(raw: Any, label: str) -> dict:
    if not isinstance(raw, Mapping) or set(raw) != TALIB_BLOCK_KEYS:
        raise RebuildError(f"{label}: talib must be None or a mapping with keys {sorted(TALIB_BLOCK_KEYS)}")
    function = raw["function"]
    if type(function) is not str or _FUNCTION_RE.fullmatch(function) is None:
        raise RebuildError(f"{label}: talib.function must be an upper-case TA function name")
    outputs = raw["outputs"]
    if type(outputs) is not list or not outputs:
        raise RebuildError(f"{label}: talib.outputs must be a non-empty list")
    if any(type(o) is not str or o == "" for o in outputs) or len(set(outputs)) != len(outputs):
        raise RebuildError(f"{label}: talib.outputs must be unique non-empty str")
    params = raw["parameters"]
    if not isinstance(params, Mapping):
        raise RebuildError(f"{label}: talib.parameters must be a mapping")
    for k, v in params.items():
        if type(k) is not str or k == "":
            raise RebuildError(f"{label}: talib.parameters keys must be str")
        if not _is_param_value(v):
            raise RebuildError(f"{label}: talib.parameters[{k!r}] must be int or finite float")
    lookback = raw["lookback"]
    if not _is_int(lookback) or lookback < 0:
        raise RebuildError(f"{label}: talib.lookback must be a non-negative int")
    return {"function": function, "outputs": list(outputs), "parameters": dict(params), "lookback": lookback}


def _validate_specs(feature_specs: Any) -> list:
    if not isinstance(feature_specs, (list, tuple)) or not feature_specs:
        raise RebuildError("feature_specs must be a non-empty list")
    specs: list = []
    seen: set = set()
    for pos, raw in enumerate(feature_specs):
        label = f"feature_specs[{pos}]"
        if not isinstance(raw, Mapping):
            raise RebuildError(f"{label} must be a mapping")
        for key in ("name", "family", "talib"):
            if key not in raw:
                raise RebuildError(f"{label} missing key {key!r}")
        name, family, talib_raw = raw["name"], raw["family"], raw["talib"]
        if type(name) is not str or name == "":
            raise RebuildError(f"{label}.name must be a non-empty str")
        label = f"feature {name!r}"
        if name in seen:
            raise RebuildError(f"duplicate feature name {name!r}")
        seen.add(name)
        if type(family) is not str or family not in FAMILIES:
            raise RebuildError(f"{label}: unknown family {family!r}")

        if family in TALIB_FAMILIES:
            if talib_raw is None:
                raise RebuildError(f"{label}: family {family!r} requires a talib block")
            talib = _validate_talib_block(talib_raw, label)
        else:
            if talib_raw is not None:
                raise RebuildError(f"{label}: family {family!r} must have talib=None")
            talib = None

        period: int | None = None
        if family in _PERIOD_PATTERNS:
            pattern, bare_ok = _PERIOD_PATTERNS[family]
            match = pattern.fullmatch(name)
            if match is None:
                raise RebuildError(f"{label}: name does not match family {family!r}")
            if match.group(1) is None:
                if not bare_ok:
                    raise RebuildError(f"{label}: period required")
                period = BARE_RSV_PERIOD if family == "rsv" else None
            else:
                period = int(match.group(1))
                if period > _MAX_PERIOD:
                    raise RebuildError(f"{label}: period too large")
        elif family == "valuation":
            if name not in VALUATION_NAMES:
                raise RebuildError(f"{label}: valuation name must be one of {VALUATION_NAMES}")
        elif family == "lagged_price":
            if name not in LAGGED_PRICE_COLUMNS:
                raise RebuildError(f"{label}: lagged_price name must be one of {sorted(LAGGED_PRICE_COLUMNS)}")

        if family == "sma":
            if talib["function"] != "SMA":
                raise RebuildError(f"{label}: sma requires talib.function 'SMA'")
            if talib["outputs"] != ["real"]:
                raise RebuildError(f"{label}: sma requires outputs ['real']")
            tp = talib["parameters"].get("timeperiod")
            if not _is_int(tp) or tp != period:
                raise RebuildError(f"{label}: parameters.timeperiod must equal {period}")
        elif family == "kd":
            if talib["function"] != "STOCH":
                raise RebuildError(f"{label}: kd requires talib.function 'STOCH'")
            if sorted(talib["outputs"]) != ["slowd", "slowk"]:
                raise RebuildError(f"{label}: kd requires outputs exactly slowk/slowd")
        elif family == "talib":
            if len(talib["outputs"]) != 1:
                raise RebuildError(f"{label}: talib family requires exactly one output")

        key = _group_key(talib["function"], talib["parameters"]) if talib is not None else None
        specs.append(_Spec(name=name, family=family, period=period, talib=talib, key=key))
    return specs


# ---------------------------------------------------------------------------
# TA factory
# ---------------------------------------------------------------------------


def _as_output_array(obj: Any, n: int, label: str) -> np.ndarray:
    if isinstance(obj, pd.Series):
        arr = obj.to_numpy()
    elif isinstance(obj, np.ndarray):
        arr = obj
    else:
        raise RebuildError(f"{label}: output must be ndarray or Series, got {type(obj).__name__}")
    if arr.dtype.kind not in "iuf":
        raise RebuildError(f"{label}: output dtype {arr.dtype} is not numeric")
    if arr.shape != (n,):
        raise RebuildError(f"{label}: output shape {arr.shape} != ({n},)")
    return arr.astype(np.float64, copy=True)


def _normalize_outputs(result: Any, names: list, n: int, label: str) -> list:
    if len(names) == 1:
        if isinstance(result, (list, tuple)):
            raise RebuildError(f"{label}: single-output callable must return an array, not {type(result).__name__}")
        return [_as_output_array(result, n, label)]
    if not isinstance(result, (list, tuple)) or len(result) != len(names):
        raise RebuildError(f"{label}: expected list/tuple of {len(names)} outputs")
    return [_as_output_array(r, n, f"{label}[{nm}]") for r, nm in zip(result, names)]


def _ta_settings() -> dict:
    import talib
    unstable = {}
    for name in talib.get_functions():
        try:
            unstable[name] = int(talib.get_unstable_period(name))
        except KeyError:
            continue
    version = talib.__ta_version__
    return {
        "talib_c": version.decode() if isinstance(version, bytes) else str(version),
        "talib_compatibility": int(talib.get_compatibility()),
        "talib_unstable_periods": unstable,
    }


def default_indicator_factory(function: str, parameters: dict) -> tuple:
    """以 talib.abstract.Function 建立 (output_names, callable)。設定錯誤一律 RebuildError。"""
    try:
        import talib
        from talib import abstract
    except ImportError as exc:
        raise RebuildError("TA-Lib is not importable") from exc
    settings = _ta_settings()
    if settings["talib_compatibility"] != 0 or any(settings["talib_unstable_periods"].values()):
        raise RebuildError("TA-Lib global compatibility/unstable periods must use default zero settings")
    if function not in set(talib.get_functions()):
        raise RebuildError(f"unknown TA-Lib function {function!r}")
    try:
        fn = abstract.Function(function)
    except Exception as exc:
        raise RebuildError(f"cannot construct TA-Lib function {function!r}") from exc

    defaults = dict(fn.parameters)
    if set(parameters) != set(defaults):
        raise RebuildError(
            f"{function}: parameters keys {sorted(parameters)} != TA-Lib definition {sorted(defaults)}"
        )
    for key, default in defaults.items():
        value = parameters[key]
        if type(default) is int:
            ok = _is_int(value)
        elif type(default) is float:
            ok = type(value) is float and math.isfinite(value)
        else:
            ok = False
        if not ok:
            raise RebuildError(
                f"{function}: parameter {key!r} type {type(value).__name__} != definition {type(default).__name__}"
            )

    needed: list = []
    for spec in dict(fn.input_names).values():
        needed.extend([spec] if isinstance(spec, str) else list(spec))
    unsupported = sorted(set(needed) - set(TA_INPUT_KEYS))
    if unsupported:
        raise RebuildError(f"{function}: unsupported input series {unsupported}")

    try:
        fn.set_parameters(dict(parameters))
    except Exception as exc:
        raise RebuildError(f"{function}: set_parameters rejected {parameters}") from exc
    if dict(fn.parameters) != dict(parameters):
        raise RebuildError(f"{function}: set_parameters did not retain {parameters}")
    output_names = [str(x) for x in fn.output_names]

    def call(inputs: dict) -> Any:
        arrays = {k: np.ascontiguousarray(np.asarray(inputs[k], dtype=np.float64)) for k in TA_INPUT_KEYS}
        return fn.run(arrays)

    # 合成資料探測：TA-Lib 的參數範圍錯誤（如 SMA timeperiod=1）在此轉成設定錯誤，
    # 而不是在每檔股票被當成輸入失敗填 NaN。
    steps = np.arange(_PROBE_LENGTH, dtype=np.float64)
    base = 10.0 + 0.1 * steps + np.sin(steps)
    probe = {
        "open": base,
        "high": base + 1.0,
        "low": base - 1.0,
        "close": base + 0.5,
        "volume": 1000.0 + steps,
    }
    try:
        result = call(probe)
    except Exception as exc:
        raise RebuildError(f"{function}: TA-Lib rejected parameters {parameters}") from exc
    _normalize_outputs(result, output_names, _PROBE_LENGTH, f"{function} probe")
    return output_names, call


def _resolve_groups(specs: list, factory: Callable) -> dict:
    groups: dict = {}
    for spec in specs:
        if spec.talib is None:
            continue
        group = groups.get(spec.key)
        if group is None:
            function, params = spec.talib["function"], spec.talib["parameters"]
            try:
                result = factory(function, dict(params))
            except RebuildError:
                raise
            except Exception as exc:
                raise RebuildError(f"indicator factory failed for {function} {params}: {type(exc).__name__}") from exc
            if not isinstance(result, (tuple, list)) or len(result) != 2:
                raise RebuildError(f"indicator factory for {function} must return (output_names, callable)")
            names, call = result
            if (
                type(names) is not list
                or not names
                or any(type(x) is not str or x == "" for x in names)
                or len(set(names)) != len(names)
            ):
                raise RebuildError(f"indicator factory for {function} returned invalid output_names")
            if not callable(call):
                raise RebuildError(f"indicator factory for {function} returned a non-callable")
            group = {
                "function": function,
                "parameters": dict(params),
                "output_names": list(names),
                "call": call,
                "needed": [],
                "features": [],
                "calls": 0,
                "errors": 0,
            }
            groups[spec.key] = group
        for out in spec.talib["outputs"]:
            if out not in group["output_names"]:
                raise RebuildError(
                    f"feature {spec.name!r}: output {out!r} not in {group['function']} outputs {group['output_names']}"
                )
            if out not in group["needed"]:
                group["needed"].append(out)
        group["features"].append(spec.name)
    return groups


def _run_group(group: dict, ta_inputs: dict, index: pd.Index, columns: list, start_date: str, errors: list) -> dict:
    names = group["output_names"]
    n = len(index)
    collected = {name: {} for name in group["needed"]}
    label = f"{group['function']} {group['parameters']}"
    for stock in columns:
        inputs = {k: ta_inputs[k][stock].copy() for k in TA_INPUT_KEYS}
        group["calls"] += 1
        try:
            result = group["call"](inputs)
        except Exception as exc:  # KeyboardInterrupt/SystemExit 不攔截
            group["errors"] += 1
            errors.append(
                {
                    "function": group["function"],
                    "parameters": dict(group["parameters"]),
                    "stock_id": stock,
                    "exception_type": type(exc).__name__,
                }
            )
            for name in collected:
                collected[name][stock] = np.full(n, np.nan, dtype=np.float64)
            continue
        arrays = _normalize_outputs(result, names, n, f"{label} stock {stock!r}")
        for name, arr in zip(names, arrays):
            if name in collected:
                collected[name][stock] = arr
    frames = {}
    for name, data in collected.items():
        frame = pd.DataFrame(data, index=index, columns=list(columns))
        frames[name] = _slice_from(frame, start_date)
    return frames


# ---------------------------------------------------------------------------
# 對齊
# ---------------------------------------------------------------------------


def _union_frame(series_by_stock: dict, mode: str) -> pd.DataFrame:
    """pd.DataFrame(dict_of_series) 跨股日期聯集；ascending 模式才明確 sort_index。"""
    frame = pd.DataFrame(series_by_stock)
    if mode == "ascending":
        frame = frame.sort_index()
    return frame


def _blocks(sid: np.ndarray) -> dict:
    n = len(sid)
    if n == 0:
        return {}
    cut = np.flatnonzero(np.not_equal(sid[1:], sid[:-1]).astype(bool)) + 1
    starts = np.concatenate(([0], cut))
    ends = np.concatenate((cut, [n]))
    return {sid[s]: (int(s), int(e)) for s, e in zip(starts, ends)}


def _build_frames(df: pd.DataFrame, value_columns: tuple, ctx: SimpleNamespace) -> tuple:
    dates_all = df["date"].to_numpy()
    mask = dates_all >= ctx.start64
    sid = df["stock_id"].to_numpy(dtype=object)[mask]
    dates = dates_all[mask]
    blocks = _blocks(sid)
    index_by_stock = {stock: pd.DatetimeIndex(dates[a:b]) for stock, (a, b) in blocks.items()}
    empty_index = pd.DatetimeIndex(np.array([], dtype="datetime64[ns]"))
    frames = {}
    for col in value_columns:
        values = df[col].to_numpy(dtype=np.float64)[mask]
        if col == "volume":
            values = values / VOLUME_DIVISOR
        data = {}
        for stock in ctx.universe:
            idx = index_by_stock.get(stock)
            if idx is None:
                data[stock] = pd.Series(np.empty(0, dtype=np.float64), index=empty_index, dtype=np.float64)
            else:
                a, b = blocks[stock]
                data[stock] = pd.Series(values[a:b], index=idx, dtype=np.float64)
        frame = _union_frame(data, ctx.mode)
        frame = frame.ffill()
        frame = _slice_from(frame, ctx.start_date)
        frames[col] = frame[list(ctx.selected)]
    return frames, int(len(df)), int(mask.sum())


def _sample(frame: pd.DataFrame, sample_index: pd.DatetimeIndex, name: str, selected: list) -> np.ndarray:
    try:
        sampled = frame.reindex(sample_index, method="ffill")
    except (KeyError, TypeError, ValueError) as exc:
        raise RebuildError(
            f"feature {name!r}: reindex(method='ffill') failed on {_frame_info(frame.index)['direction']} index"
        ) from exc
    if list(sampled.columns) != list(selected):
        raise RebuildError(f"feature {name!r}: column order differs from selected_stocks")
    return sampled.to_numpy(dtype=np.float64).reshape(-1)


def _feature_frame(spec: _Spec, price: dict, rev: pd.DataFrame, ta_outputs: Callable) -> pd.DataFrame:
    family, n = spec.family, spec.period
    close = price["close"]
    if family == "acc":
        return close.shift(n) / (close.shift(2 * n) + close) * 2
    if family == "bias":
        return close / close.rolling(n, min_periods=1).mean()
    if family == "rsv":
        low = close.rolling(n, min_periods=1).min()
        high = close.rolling(n, min_periods=1).max()
        return (close - low) / (high - low)
    if family == "mom":
        return (rev / rev.shift(1)).shift(n)
    if family == "valuation":
        return price[spec.name]
    if family == "lagged_price":
        return price[LAGGED_PRICE_COLUMNS[spec.name]].shift(1)
    outputs = ta_outputs(spec.key)
    if family == "sma":
        return outputs["real"]
    if family == "kd":
        slowk, slowd = outputs["slowk"], outputs["slowd"]
        if n is None:
            return slowk - slowd
        return slowk.rolling(n, min_periods=1).mean() - slowd.rolling(n, min_periods=1).mean()
    if family == "talib":
        return outputs[spec.talib["outputs"][0]]
    raise RebuildError(f"unhandled family {family!r}")  # pragma: no cover


def _runtime(injected: bool) -> dict:
    info = {
        "python": platform.python_version(),
        "numpy": str(np.__version__),
        "pandas": str(pd.__version__),
    }
    if injected:
        info["talib"] = "injected"
        info["indicator_factory"] = "injected"
    else:
        try:
            import talib

            info["talib"] = str(talib.__version__)
            info.update(_ta_settings())
        except ImportError:
            info["talib"] = "unavailable"
        info["indicator_factory"] = "talib.abstract.Function"
    return info


# ---------------------------------------------------------------------------
# 主函式
# ---------------------------------------------------------------------------


def rebuild(
    prices: pd.DataFrame,
    revenues: pd.DataFrame,
    context: Mapping,
    feature_specs: list,
    indicator_factory: Callable | None = None,
) -> tuple:
    """回傳 (matrix, row_keys, feature_names, report)。不修改任何輸入。"""
    ctx = _validate_context(context)
    _validate_table(prices, PRICE_COLUMNS, PRICE_VALUE_COLUMNS, ("open",), "prices", ctx.universe_set)
    _validate_table(revenues, REVENUE_COLUMNS, REVENUE_VALUE_COLUMNS, ("rev",), "revenues", ctx.universe_set)
    specs = _validate_specs(feature_specs)

    injected = indicator_factory is not None
    if injected and not callable(indicator_factory):
        raise RebuildError("indicator_factory must be callable or None")
    factory = indicator_factory if injected else default_indicator_factory
    groups = _resolve_groups(specs, factory)

    # 價格
    price, price_raw_rows, price_filtered_rows = _build_frames(prices, PRICE_VALUE_COLUMNS, ctx)
    if price_filtered_rows == 0:
        raise RebuildError("no price rows remain after filtering date >= start_date")
    close_index = price["close"].index
    for col, frame in price.items():
        if not frame.index.equals(close_index):
            raise RebuildError(f"price column {col!r} date index differs from close")

    # 營收
    rev_frames, rev_raw_rows, rev_filtered_rows = _build_frames(revenues, REVENUE_VALUE_COLUMNS, ctx)
    rev = rev_frames["rev"]
    if ctx.revenue_shift:
        rev = rev.shift(-1)
        rev = rev.ffill()
    try:
        rev = rev.set_axis(rev.index + pd.Timedelta(days=ctx.month_offset_days), axis=0)
    except (OverflowError, ValueError) as exc:
        raise RebuildError("month_offset_days overflows the revenue calendar") from exc
    missing = ctx.sample_index[~ctx.sample_index.isin(rev.index)]
    if len(missing):
        raise RebuildError(
            f"sample_dates not in shifted revenue calendar: {[_iso(t) for t in missing[:5]]}"
        )

    # 計算
    selected = list(ctx.selected)
    n_dates, n_stocks, n_features = len(ctx.sample_index), len(selected), len(specs)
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
                ta_state["inputs"] = {k: price[k].ffill() for k in TA_INPUT_KEYS}
            ta_cache[key] = _run_group(groups[key], ta_state["inputs"], close_index, selected, ctx.start_date, ta_errors)
        return ta_cache[key]

    feature_stats = []
    for j, spec in enumerate(specs):
        frame = _feature_frame(spec, price, rev, ta_outputs)
        column = _sample(frame, ctx.sample_index, spec.name, selected)
        if column.shape != (n_dates * n_stocks,):
            raise RebuildError(f"feature {spec.name!r}: sampled shape mismatch")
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

    row_keys = [(d, s) for d in ctx.sample_dates for s in selected]
    feature_names = [spec.name for spec in specs]
    family_counts = {fam: 0 for fam in FAMILIES}
    for spec in specs:
        family_counts[spec.family] += 1

    report = {
        "schema": REPORT_SCHEMA,
        "status": REPORT_STATUS,
        "runtime": _runtime(injected),
        "context": {
            "schema": CONTEXT_SCHEMA,
            "start_date": ctx.start_date,
            "mode": ctx.mode,
            "source_universe": list(ctx.universe),
            "selected_stocks": selected,
            "sample_dates": list(ctx.sample_dates),
            "revenue_shift": ctx.revenue_shift,
            "month_offset_days": ctx.month_offset_days,
            "claims": {"point_in_time_verified": False, "cache_provenance_verified": False},
        },
        "shape": {
            "rows": n_dates * n_stocks,
            "columns": n_features,
            "sample_dates": n_dates,
            "selected_stocks": n_stocks,
        },
        "row_order": "sample_date_major_selected_stock_minor",
        "feature_names": feature_names,
        "family_counts": family_counts,
        "feature_stats": feature_stats,
        "inputs": {
            "prices": {
                "raw_rows": price_raw_rows,
                "filtered_rows": price_filtered_rows,
                "frame": _frame_info(close_index),
            },
            "revenues": {
                "raw_rows": rev_raw_rows,
                "filtered_rows": rev_filtered_rows,
                "frame": _frame_info(rev.index),
            },
        },
        "volume_scaling": {
            "column": "volume",
            "divisor": VOLUME_DIVISOR,
            "source_unit": "shares",
            "candidate_unit": "thousand_shares",
        },
        "revenue_calendar": {
            "dates": [_iso(t) for t in rev.index],
            "count": int(len(rev.index)),
            "revenue_shift": ctx.revenue_shift,
            "month_offset_days": ctx.month_offset_days,
            "sample_dates_subset": True,
            "labels_are_announcement_times": False,
        },
        "ta": {
            "group_count": len(groups),
            "factory_calls": len(groups),
            "call_count": int(sum(g["calls"] for g in groups.values())),
            "error_count": len(ta_errors),
            "groups": [
                {
                    "function": g["function"],
                    "parameters": dict(g["parameters"]),
                    "output_names": list(g["output_names"]),
                    "used_outputs": list(g["needed"]),
                    "features": list(g["features"]),
                    "calls": g["calls"],
                    "errors": g["errors"],
                }
                for g in groups.values()
            ],
            "errors": ta_errors,
        },
        "claims": {"point_in_time_verified": False, "cache_provenance_verified": False},
        "all_requested_features_computed": True,
        "notes": [
            "all_requested_features_computed only means every spec column was computed from raw inputs; it is not provenance proof",
            "revenue date labels are not announcement times; point-in-time availability is unverified",
            "TA outputs and STOCH frames for kd are label-sliced [start_date:] as in the source; equivalence with legacy behaviour on non-ascending indexes under other pandas versions is not claimed",
            "TA receives the full aligned history (no ndays/lookback trimming); per-stock callable exceptions fill NaN",
            "pe/pn/dy are the aligned stored valuation columns; no current-day revaluation",
        ],
    }
    try:
        json.dumps(report, allow_nan=False)
    except (TypeError, ValueError) as exc:  # pragma: no cover - 防禦
        raise RebuildError("report is not strict-JSON serializable") from exc
    return matrix, row_keys, feature_names, report
