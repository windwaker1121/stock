"""18 欄 sampled 特徵的替換與對齊（純函式）。

只做「依 (date, stock_id) 鍵對齊後替換固定 18 欄」與差異統計。
不做 IO、hash 綁定、前處理、gate 計算或模型推論；這些由上層驗收流程負責。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any

import numpy as np
import pandas as pd

SCHEMA = "price-feature-overlay/1"
STATUS = "partial_rebuild_overlay"

FEATURES: tuple[str, ...] = (
    "acc5", "acc10", "acc20", "acc60", "acc120", "acc240",
    "bias5", "bias10", "bias20", "bias60", "bias120", "bias240",
    "rsv", "rsv10", "rsv20", "rsv60", "rsv120", "rsv240",
)

_FLOAT64 = np.dtype(np.float64)
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_INDEX_NAME_ORDERS = (("date", "stock_id"), ("stock_id", "date"))
# datetime64[ns] 可表示的午夜日期範圍：
# Timestamp.min = 1677-09-21 00:12:43.145224193 → 1677-09-21 午夜不可表示
# Timestamp.max = 2262-04-11 23:47:16.854775807 → 2262-04-11 午夜可表示
_MIN_DAY = _dt.date(1677, 9, 22)
_MAX_DAY = _dt.date(2262, 4, 11)


class OverlayError(ValueError):
    """輸入不符合契約。拋出時不會修改任何輸入。"""


Key = tuple[str, str]


def _is_native_float64(dtype: Any) -> bool:
    return isinstance(dtype, np.dtype) and dtype == _FLOAT64 and dtype.isnative


def _bits(a: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(a).view(np.uint64)


def _validate_feature_names(feature_names: Any) -> None:
    if (
        type(feature_names) is not list
        or not all(isinstance(n, str) for n in feature_names)
        or feature_names != list(FEATURES)
    ):
        raise OverlayError("feature_names 必須恰為 FEATURES 的有序 list")


def _validate_source(source: Any) -> list[Key]:
    """驗證 source，回傳每一列的標準化鍵 (YYYY-MM-DD, stock_id)，順序同 source。"""
    if not isinstance(source, pd.DataFrame):
        raise OverlayError("source 必須是 pandas.DataFrame")

    cols = list(source.columns)
    for c in cols:
        if not isinstance(c, str) or c == "":
            raise OverlayError(f"source.columns 必須全是非空 str，發現 {c!r}")
    if len(set(cols)) != len(cols):
        raise OverlayError("source.columns 不可重複")
    col_set = set(cols)
    missing = [f for f in FEATURES if f not in col_set]
    if missing:
        raise OverlayError(f"source.columns 缺少特徵欄：{missing}")
    for c, dt in zip(cols, source.dtypes.tolist()):
        if not _is_native_float64(dt):
            raise OverlayError(f"source.columns[{c!r}] dtype 必須是 native float64，實際為 {dt}")

    idx = source.index
    if not isinstance(idx, pd.MultiIndex) or idx.nlevels != 2:
        raise OverlayError("source.index 必須是 2 層 MultiIndex")
    if tuple(idx.names) not in _INDEX_NAME_ORDERS:
        raise OverlayError(f"source.index names 必須為 date/stock_id，實際為 {list(idx.names)}")
    if len(idx) == 0:
        raise OverlayError("source.index 不可為空")
    if not idx.is_unique:
        raise OverlayError("source.index 必須 unique")

    dates = idx.get_level_values("date")
    if not isinstance(dates, pd.DatetimeIndex):
        raise OverlayError(f"source.index date 層必須是 DatetimeIndex，實際為 {dates.dtype}")
    if dates.tz is not None:
        raise OverlayError("source.index date 層不可帶時區")
    if dates.hasnans:
        raise OverlayError("source.index date 層不可含 NaT")
    if not bool(np.all(dates == dates.normalize())):
        raise OverlayError("source.index date 層必須全為 00:00:00")

    sids = idx.get_level_values("stock_id").tolist()
    for s in sids:
        if not isinstance(s, str) or s == "":
            raise OverlayError(f"source.index stock_id 必須是非空 str，發現 {s!r}")

    keys = [
        (f"{y:04d}-{m:02d}-{d:02d}", s)
        for y, m, d, s in zip(dates.year.tolist(), dates.month.tolist(), dates.day.tolist(), sids)
    ]
    if len(set(keys)) != len(keys):  # 防禦：理論上 unique+午夜 已保證
        raise OverlayError("source.index 標準化後鍵重複")
    return keys


def _validate_row_keys(row_keys: Any) -> list[Key]:
    if type(row_keys) is not list:
        raise OverlayError("row_keys 必須是 list")
    out: list[Key] = []
    for i, item in enumerate(row_keys):
        if type(item) is not list or len(item) != 2:
            raise OverlayError(f"row_keys[{i}] 必須是恰兩元素的 list [date, stock_id]")
        d, s = item
        if not isinstance(d, str) or _DATE_RE.fullmatch(d) is None:
            raise OverlayError(f"row_keys[{i}] 日期必須是 YYYY-MM-DD 字串，發現 {d!r}")
        try:
            day = _dt.date(int(d[0:4]), int(d[5:7]), int(d[8:10]))
        except ValueError:
            raise OverlayError(f"row_keys[{i}] 日期不存在：{d!r}") from None
        if not (_MIN_DAY <= day <= _MAX_DAY):
            raise OverlayError(f"row_keys[{i}] 日期超出 datetime64[ns] 範圍：{d!r}")
        if not isinstance(s, str) or s == "":
            raise OverlayError(f"row_keys[{i}] stock_id 必須是非空 str，發現 {s!r}")
        out.append((d, s))
    if len(set(out)) != len(out):
        raise OverlayError("row_keys 有重複鍵")
    return out


def _validate_matrix(matrix: Any, n_rows: int) -> None:
    if type(matrix) is not np.ndarray:
        raise OverlayError("matrix 必須是 numpy.ndarray（不接受子類別）")
    if not _is_native_float64(matrix.dtype):
        raise OverlayError(f"matrix dtype 必須是 native float64，實際為 {matrix.dtype}")
    if matrix.ndim != 2 or matrix.shape != (n_rows, len(FEATURES)):
        raise OverlayError(f"matrix shape 必須為 {(n_rows, len(FEATURES))}，實際為 {matrix.shape}")


def _compare(old: np.ndarray, new: np.ndarray) -> dict[str, Any]:
    ob, nb = _bits(old), _bits(new)
    joint = np.isfinite(old) & np.isfinite(new)
    o_nan, n_nan = np.isnan(old), np.isnan(new)
    with np.errstate(over="ignore", invalid="ignore"):
        diff = np.abs(old[joint] - new[joint])
    overflow_count = int(np.count_nonzero(~np.isfinite(diff)))
    if diff.size == 0 or overflow_count:
        max_abs = None
    else:
        max_abs = float(diff.max())
    return {
        "joint_finite_count": int(np.count_nonzero(joint)),
        "finite_numeric_differences": int(np.count_nonzero(joint & (old != new))),
        "finite_bit_differences": int(np.count_nonzero(joint & (ob != nb))),
        "nan_mask_differences": int(np.count_nonzero(o_nan != n_nan)),
        "positive_inf_mask_differences": int(np.count_nonzero(np.isposinf(old) != np.isposinf(new))),
        "negative_inf_mask_differences": int(np.count_nonzero(np.isneginf(old) != np.isneginf(new))),
        "nan_encoding_differences": int(np.count_nonzero(o_nan & n_nan & (ob != nb))),
        "max_abs_difference": max_abs,
        "overflow_count": overflow_count,
    }


def apply_block(
    source: pd.DataFrame,
    matrix: np.ndarray,
    row_keys: list,
    feature_names: list,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """依鍵對齊後，以 matrix 取代 source 的 18 個 FEATURES 欄。

    回傳 (new_df, report)。new_df 的 index/columns 與 source 完全相同，
    非 FEATURES 欄逐位元不變。不修改任何輸入。
    """
    _validate_feature_names(feature_names)
    source_keys = _validate_source(source)
    keys = _validate_row_keys(row_keys)
    _validate_matrix(matrix, len(keys))

    key_pos = {k: i for i, k in enumerate(keys)}
    source_set = set(source_keys)
    if source_set != key_pos.keys():
        missing = sorted(source_set - key_pos.keys())
        unknown = sorted(key_pos.keys() - source_set)
        raise OverlayError(
            f"row_keys 與 source.index 鍵集合不一致：缺少 {len(missing)} 筆 {missing[:3]}，"
            f"未知 {len(unknown)} 筆 {unknown[:3]}"
        )
    # 兩邊皆 unique 且集合相等 → 一對一
    n = len(source_keys)
    positions = np.fromiter((key_pos[k] for k in source_keys), dtype=np.intp, count=n)
    aligned = matrix[positions, :]  # fancy indexing 產生新陣列，不與 matrix 共用記憶體

    col_loc = {c: i for i, c in enumerate(source.columns)}
    new_df = source.copy(deep=True)
    comparisons: dict[str, Any] = {}
    for j, name in enumerate(FEATURES):
        loc = col_loc[name]
        new_col = np.ascontiguousarray(aligned[:, j]).copy()
        comparisons[name] = _compare(source.iloc[:, loc].to_numpy(), new_col)
        new_df.isetitem(loc, new_col)

    # 自我檢查：index/columns/dtype 不變、未替換欄逐位元相同、替換欄等於對齊結果
    if not (
        new_df.index.equals(source.index)
        and list(new_df.index.names) == list(source.index.names)
        and list(new_df.columns) == list(source.columns)
        and all(_is_native_float64(dt) for dt in new_df.dtypes.tolist())
    ):
        raise OverlayError("內部自我檢查失敗：index/columns/dtype 改變")
    feature_set = set(FEATURES)
    for c, loc in col_loc.items():
        new_bits = _bits(new_df.iloc[:, loc].to_numpy())
        if c in feature_set:
            expected = _bits(aligned[:, FEATURES.index(c)])
        else:
            expected = _bits(source.iloc[:, loc].to_numpy())
        if not np.array_equal(new_bits, expected):
            raise OverlayError(f"內部自我檢查失敗：欄 {c!r} 位元不符")

    total = len(col_loc)
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "status": STATUS,
        "rows": n,
        "total_feature_count": total,
        "replaced_feature_count": len(FEATURES),
        "cached_feature_count": total - len(FEATURES),
        "feature_names": list(FEATURES),
        "index_level_order": [str(x) for x in source.index.names],
        "matrix_row_order_matched_source": bool(np.array_equal(positions, np.arange(n))),
        "row_order_preserved": True,
        "untouched_columns_bit_identical": True,
        "feature_comparisons": comparisons,
        # 聲明：本工具只做對齊替換，不是來源證明，也不宣稱模型結果相同
        "point_in_time_verified": False,
        "full_feature_rebuild": False,
        "source_hash_verified": False,
        "model_output_equivalence_claimed": False,
    }
    return new_df, report
