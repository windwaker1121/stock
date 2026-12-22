"""full_features 的合成小資料 unittest（尚未執行；由 Codex 執行）。"""

from __future__ import annotations

import copy
import json
import math
import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import full_features as ff  # noqa: E402

try:
    import talib  # noqa: F401

    HAVE_TALIB = True
except ImportError:  # pragma: no cover
    HAVE_TALIB = False

NAN = float("nan")
INF = float("inf")
PRICE_COLS = list(ff.PRICE_COLUMNS)
REV_COLS = list(ff.REVENUE_COLUMNS)
STOCH_PARAMS = {"fastk_period": 5, "slowk_period": 3, "slowk_matype": 0, "slowd_period": 3, "slowd_matype": 0}


# ---------------------------------------------------------------------------
# 建構工具
# ---------------------------------------------------------------------------


def prow(sid, date, close, open_=None, high=None, low=None, volume=1000.0, pe=1.0, pn=1.0, dy=1.0):
    return {
        "stock_id": sid,
        "date": date,
        "open": close if open_ is None else open_,
        "close": close,
        "high": close if high is None else high,
        "low": close if low is None else low,
        "volume": volume,
        "pe": pe,
        "pn": pn,
        "dy": dy,
    }


def _finish(df, value_cols):
    df["date"] = pd.to_datetime(df["date"]).astype("datetime64[ns]")
    for c in value_cols:
        df[c] = df[c].astype("float64")
    df["stock_id"] = df["stock_id"].astype(object)
    return df.sort_values(["stock_id", "date"], ascending=[True, False], kind="mergesort").reset_index(drop=True)


def make_prices(rows):
    if not rows:
        return pd.DataFrame(
            {
                "stock_id": pd.Series([], dtype=object),
                "date": pd.Series([], dtype="datetime64[ns]"),
                **{c: pd.Series([], dtype="float64") for c in PRICE_COLS[2:]},
            }
        )
    return _finish(pd.DataFrame(rows, columns=PRICE_COLS), PRICE_COLS[2:])


def make_revenues(rows):
    if not rows:
        return pd.DataFrame(
            {
                "stock_id": pd.Series([], dtype=object),
                "date": pd.Series([], dtype="datetime64[ns]"),
                "rev": pd.Series([], dtype="float64"),
            }
        )
    return _finish(pd.DataFrame(rows, columns=REV_COLS), ["rev"])


def make_context(**over):
    ctx = {
        "schema": "full-feature-context/1",
        "start_date": "2024-01-01",
        "mode": "ascending",
        "source_universe": ["A"],
        "selected_stocks": ["A"],
        "sample_dates": ["2024-01-01"],
        "revenue_shift": False,
        "month_offset_days": 0,
        "claims": {"point_in_time_verified": False, "cache_provenance_verified": False},
    }
    ctx.update(over)
    return ctx


def spec(name, family, talib=None):
    # formula 等額外欄位必須被忽略，不得 eval/exec
    return {"name": name, "family": family, "talib": talib, "formula": "raise SystemExit", "history": []}


def tblock(function, outputs, parameters, lookback=0):
    return {"function": function, "outputs": list(outputs), "parameters": dict(parameters), "lookback": lookback}


def days(start, n):
    return [d.strftime("%Y-%m-%d") for d in pd.date_range(start, periods=n, freq="D")]


def rev_rows(sid, dates, value=1.0):
    return [(sid, d, value) for d in dates]


class FakeFactory:
    """table: function -> (output_names, impl(inputs, parameters))。"""

    def __init__(self, table):
        self.table = table
        self.calls = []
        self.invocations = []

    def __call__(self, function, parameters):
        self.calls.append((function, dict(parameters)))
        names, impl = self.table[function]

        def call(inputs):
            self.invocations.append((function, inputs["close"].name, {k: v.copy() for k, v in inputs.items()}))
            return impl(inputs, parameters)

        return list(names), call


def col(matrix, names, name):
    return matrix[:, names.index(name)]


def assert_vals(tc, actual, expected):
    np.testing.assert_allclose(np.asarray(actual, dtype=float), np.asarray(expected, dtype=float), rtol=1e-12, atol=0, equal_nan=True)


# ---------------------------------------------------------------------------
# 共用資料
# ---------------------------------------------------------------------------


def union_fixture():
    prices = make_prices(
        [
            prow("A", "2023-12-29", 999.0, volume=999000.0, pe=99.0),  # start 前，須被濾掉
            prow("A", "2024-01-02", 10.0, volume=1000.0, pe=5.0),
            prow("A", "2024-01-03", 20.0, volume=2000.0, pe=6.0),
            prow("A", "2024-01-05", 40.0, volume=4000.0, pe=7.0),
            prow("B", "2024-01-03", 100.0, volume=3000.0, pe=50.0),
            prow("B", "2024-01-04", 200.0, volume=5000.0, pe=INF),
            prow("C", "2024-01-06", 1.0),  # 非 selected，但其日期須進入聯集
        ]
    )
    revenues = make_revenues(rev_rows("A", ["2024-01-02", "2024-01-04", "2024-01-06"]))
    ctx = make_context(
        source_universe=["A", "B", "C", "D"],
        selected_stocks=["B", "A"],
        sample_dates=["2024-01-02", "2024-01-04", "2024-01-06"],
    )
    specs = [spec("CLOSE", "lagged_price"), spec("VOLUME", "lagged_price"), spec("pe", "valuation")]
    return prices, revenues, ctx, specs


CLOSES6 = [10.0, 12.0, 9.0, 15.0, 15.0, 13.0]
DAYS6 = days("2024-01-01", 6)


def single_stock(closes, dates, lows=None, extra_rev_dates=None):
    rows = []
    for i, (d, c) in enumerate(zip(dates, closes)):
        rows.append(prow("A", d, c, low=None if lows is None else lows[i]))
    revenues = make_revenues(rev_rows("A", dates if extra_rev_dates is None else extra_rev_dates))
    ctx = make_context(sample_dates=list(dates), start_date=dates[0])
    return make_prices(rows), revenues, ctx


# ---------------------------------------------------------------------------
# 對齊 / 輸入
# ---------------------------------------------------------------------------


class AlignmentTests(unittest.TestCase):
    def test_union_filter_selected_order_empty_peer_and_inputs_unchanged(self):
        prices, revenues, ctx, specs = union_fixture()
        before = (prices.copy(deep=True), revenues.copy(deep=True), copy.deepcopy(ctx), copy.deepcopy(specs))
        m, keys, names, rep = ff.rebuild(prices, revenues, ctx, specs)
        pd.testing.assert_frame_equal(prices, before[0])
        pd.testing.assert_frame_equal(revenues, before[1])
        self.assertEqual(ctx, before[2])
        self.assertEqual(specs, before[3])

        self.assertEqual(m.dtype, np.float64)
        self.assertTrue(m.dtype.isnative)
        self.assertEqual(m.shape, (6, 3))
        self.assertEqual(
            keys,
            [("2024-01-02", "B"), ("2024-01-02", "A"), ("2024-01-04", "B"),
             ("2024-01-04", "A"), ("2024-01-06", "B"), ("2024-01-06", "A")],
        )
        # (02,A) CLOSE 為 NaN 證明 2023-12-29 被濾除；(06,A)=40 證明非 selected 的 C 日期 01-06 保留
        assert_vals(self, col(m, names, "CLOSE"), [NAN, NAN, 100, 20, 200, 40])
        info = rep["inputs"]["prices"]
        self.assertEqual((info["raw_rows"], info["filtered_rows"]), (7, 6))
        self.assertEqual(info["frame"], {"rows": 5, "direction": "ascending", "first": "2024-01-02", "last": "2024-01-06"})

    def test_volume_divided_by_1000_then_shifted_and_valuation_kept(self):
        prices, revenues, ctx, specs = union_fixture()
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, specs)
        assert_vals(self, col(m, names, "VOLUME"), [NAN, NAN, 3, 2, 5, 4])
        # B 的 pe=inf 原樣保留並被 ffill；不做當日重估
        assert_vals(self, col(m, names, "pe"), [NAN, 5, INF, 6, INF, 7])
        self.assertEqual(rep["volume_scaling"]["divisor"], 1000.0)
        stats = {s["name"]: s for s in rep["feature_stats"]}
        self.assertEqual((stats["pe"]["finite"], stats["pe"]["nan"], stats["pe"]["posinf"]), (3, 1, 2))

    def test_lagged_ohl_and_valuation_columns(self):
        prices = make_prices(
            [
                prow("A", "2024-01-01", 2.0, open_=1.0, high=3.0, low=0.5, pn=7.0, dy=-INF),
                prow("A", "2024-01-02", 5.0, open_=4.0, high=6.0, low=3.5, pn=8.0, dy=0.25),
            ]
        )
        revenues = make_revenues(rev_rows("A", ["2024-01-01", "2024-01-02"]))
        ctx = make_context(sample_dates=["2024-01-01", "2024-01-02"])
        specs = [spec(n, "lagged_price") for n in ("OPEN", "HIGH", "LOW")] + [spec("pn", "valuation"), spec("dy", "valuation")]
        m, _, names, _ = ff.rebuild(prices, revenues, ctx, specs)
        assert_vals(self, col(m, names, "OPEN"), [NAN, 1.0])
        assert_vals(self, col(m, names, "HIGH"), [NAN, 3.0])
        assert_vals(self, col(m, names, "LOW"), [NAN, 0.5])
        assert_vals(self, col(m, names, "pn"), [7.0, 8.0])
        assert_vals(self, col(m, names, "dy"), [-INF, 0.25])

    def test_modes_agree_when_union_is_sorted(self):
        prices, revenues, ctx, specs = union_fixture()
        # Both price AND revenue unions need differing non-empty indexes.
        revenues = make_revenues(rev_rows("A", ctx["sample_dates"]) + [("B", "2024-01-03", 2.0)])
        m1, _, _, r1 = ff.rebuild(prices, revenues, ctx, specs)
        m2, _, _, r2 = ff.rebuild(prices, revenues, dict(ctx, mode="candidate_legacy"), specs)
        np.testing.assert_array_equal(m1, m2)
        self.assertEqual(r2["context"]["mode"], "candidate_legacy")

    def test_descending_revenue_missing_slice_boundary_is_rejected(self):
        prices, revenues, ctx, specs = union_fixture()
        with self.assertRaisesRegex(ff.RebuildError, "label slice.*descending"):
            ff.rebuild(prices, revenues, dict(ctx, mode="candidate_legacy"), specs)

    def test_union_frame_legacy_does_not_sort_identical_descending_index(self):
        # 依賴 pandas 對「完全相同 index」的 union 不排序；需由 Codex 在 pandas 2.2 實測確認
        idx = pd.DatetimeIndex(["2024-01-03", "2024-01-02", "2024-01-01"])
        data = {"A": pd.Series([3.0, 2.0, 1.0], index=idx), "B": pd.Series([30.0, 20.0, 10.0], index=idx)}
        legacy = ff._union_frame(data, "candidate_legacy")
        self.assertTrue(legacy.index.equals(idx))
        asc = ff._union_frame(data, "ascending")
        self.assertTrue(asc.index.is_monotonic_increasing)
        self.assertEqual(list(asc["A"]), [1.0, 2.0, 3.0])

    def test_feature_order_follows_specs(self):
        prices, revenues, ctx, specs = union_fixture()
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, specs)
        rev_specs = list(reversed(specs))
        m2, _, names2, rep2 = ff.rebuild(prices, revenues, ctx, rev_specs)
        self.assertEqual(names, ["CLOSE", "VOLUME", "pe"])
        self.assertEqual(names2, ["pe", "VOLUME", "CLOSE"])
        self.assertEqual(rep2["feature_names"], names2)
        np.testing.assert_array_equal(m2, m[:, ::-1])


# ---------------------------------------------------------------------------
# 價格 family 手算
# ---------------------------------------------------------------------------


class PriceFamilyTests(unittest.TestCase):
    def test_acc_bias_rsv_hand_values(self):
        prices, revenues, ctx = single_stock(CLOSES6, DAYS6)
        specs = [spec("acc1", "acc"), spec("acc2", "acc"), spec("bias3", "bias"), spec("rsv2", "rsv"), spec("rsv", "rsv")]
        m, _, names, _ = ff.rebuild(prices, revenues, ctx, specs)
        assert_vals(self, col(m, names, "acc1"), [NAN, NAN, 24 / 19, 18 / 27, 30 / 24, 30 / 28])
        assert_vals(self, col(m, names, "acc2"), [NAN, NAN, NAN, NAN, 18 / 25, 30 / 25])
        np.testing.assert_allclose(
            col(m, names, "bias3"), [1.0, 12 / 11, 27 / 31, 15 / 12, 15 / 13, 39 / 43], rtol=1e-12
        )
        assert_vals(self, col(m, names, "rsv2"), [NAN, 1.0, 0.0, 1.0, NAN, 0.0])
        assert_vals(self, col(m, names, "rsv"), [NAN, 1.0, 0.0, 1.0, 1.0, 4 / 6])

    def test_leading_missing_and_constant_rsv_not_zero_filled(self):
        prices, revenues, ctx = single_stock(CLOSES6, DAYS6)
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, [spec("rsv2", "rsv"), spec("acc2", "acc")])
        rsv2 = col(m, names, "rsv2")
        self.assertTrue(math.isnan(rsv2[0]) and math.isnan(rsv2[4]))
        self.assertTrue(np.isnan(col(m, names, "acc2")[:4]).all())
        stats = {s["name"]: s for s in rep["feature_stats"]}
        self.assertEqual(stats["rsv2"]["nan"], 2)
        self.assertEqual(stats["acc2"]["nan"], 4)


# ---------------------------------------------------------------------------
# 營收
# ---------------------------------------------------------------------------

MONTHS = ["2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01"]


def revenue_fixture(**ctx_over):
    prices = make_prices([prow(s, d, 10.0) for s in ("A", "B") for d in MONTHS])
    revenues = make_revenues(
        [("A", "2023-12-01", 50.0)]  # start 前，須被濾掉
        + list(zip(["A"] * 4, MONTHS, [100.0, 120.0, 90.0, 180.0]))
        + [("B", "2024-02-01", 110.0), ("B", "2024-03-01", 220.0)]
    )
    ctx = make_context(source_universe=["A", "B"], selected_stocks=["A", "B"], sample_dates=list(MONTHS))
    ctx.update(ctx_over)
    return prices, revenues, ctx


class RevenueTests(unittest.TestCase):
    def test_mom_hand_values_and_start_filter(self):
        prices, revenues, ctx = revenue_fixture()
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, [spec("mom1", "mom"), spec("mom2", "mom")])
        # rows: (d,A),(d,B) 交錯
        assert_vals(self, col(m, names, "mom1"), [NAN, NAN, NAN, NAN, 1.2, NAN, 0.75, 2.0])
        assert_vals(self, col(m, names, "mom2"), [NAN, NAN, NAN, NAN, NAN, NAN, 1.2, NAN])
        self.assertEqual(rep["inputs"]["revenues"]["raw_rows"], 7)
        self.assertEqual(rep["inputs"]["revenues"]["filtered_rows"], 6)
        self.assertEqual(rep["revenue_calendar"]["dates"], MONTHS)

    def test_revenue_shift_minus_one_then_ffill(self):
        prices, revenues, ctx = revenue_fixture(selected_stocks=["A"], revenue_shift=True)
        m, _, names, _ = ff.rebuild(prices, revenues, ctx, [spec("mom1", "mom"), spec("mom2", "mom")])
        assert_vals(self, col(m, names, "mom1"), [NAN, NAN, 0.75, 2.0])
        assert_vals(self, col(m, names, "mom2"), [NAN, NAN, NAN, 0.75])

    def test_month_offset_and_sample_calendar_restriction(self):
        prices, revenues, ctx = revenue_fixture(
            selected_stocks=["A"], month_offset_days=5, sample_dates=["2024-01-06", "2024-03-06"]
        )
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, [spec("mom1", "mom")])
        assert_vals(self, col(m, names, "mom1"), [NAN, 1.2])
        cal = rep["revenue_calendar"]
        self.assertEqual(cal["dates"], ["2024-01-06", "2024-02-06", "2024-03-06", "2024-04-06"])
        self.assertTrue(cal["sample_dates_subset"])
        self.assertFalse(cal["labels_are_announcement_times"])
        with self.assertRaisesRegex(ff.RebuildError, "revenue calendar"):
            ff.rebuild(prices, revenues, dict(ctx, sample_dates=["2024-01-01"]), [spec("mom1", "mom")])
        with self.assertRaisesRegex(ff.RebuildError, "revenue calendar"):
            ff.rebuild(prices, revenues, dict(ctx, sample_dates=["2024-01-06", "2024-01-07"]), [spec("mom1", "mom")])


# ---------------------------------------------------------------------------
# TA
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAVE_TALIB, "TA-Lib not importable")
class RealTalibTests(unittest.TestCase):
    def test_nondefault_talib_global_state_is_rejected_without_reset(self):
        old_compat = talib.get_compatibility()
        old_unstable = talib.get_unstable_period("RSI")
        try:
            talib.set_compatibility(1)
            with self.assertRaisesRegex(ff.RebuildError, "global compatibility"):
                ff.default_indicator_factory("SMA", {"timeperiod": 3})
            self.assertEqual(talib.get_compatibility(), 1)
            talib.set_compatibility(0)
            talib.set_unstable_period("RSI", 1)
            with self.assertRaisesRegex(ff.RebuildError, "unstable periods"):
                ff.default_indicator_factory("SMA", {"timeperiod": 3})
            self.assertEqual(talib.get_unstable_period("RSI"), 1)
        finally:
            talib.set_compatibility(old_compat)
            talib.set_unstable_period("RSI", old_unstable)

    def test_real_sma_hand_values(self):
        dates = days("2024-01-01", 6)
        prices, revenues, ctx = single_stock([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dates)
        specs = [spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}, 2))]
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, specs)
        assert_vals(self, col(m, names, "sma3"), [NAN, NAN, 2.0, 3.0, 4.0, 5.0])
        self.assertNotEqual(rep["runtime"]["talib"], "injected")
        self.assertEqual(rep["ta"]["error_count"], 0)

    def test_real_talib_rejects_bad_configuration(self):
        prices, revenues, ctx = single_stock(CLOSES6, DAYS6)
        bad = {
            "float_period": spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3.0})),
            "extra_key": spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3, "x": 1})),
            "period_out_of_range": spec("sma1", "sma", tblock("SMA", ["real"], {"timeperiod": 1})),
            "unknown_function": spec("X", "talib", tblock("NOT_A_FUNCTION", ["real"], {})),
            "missing_param": spec("kd", "kd", tblock("STOCH", ["slowk", "slowd"], {"fastk_period": 5})),
            "unknown_output": spec("STOCHx", "talib", tblock("STOCH", ["fastk"], STOCH_PARAMS)),
        }
        for label, s in bad.items():
            with self.subTest(label), self.assertRaises(ff.RebuildError):
                ff.rebuild(prices, revenues, ctx, [s])


class FakeTaTests(unittest.TestCase):
    def stoch_factory(self):
        return FakeFactory(
            {"STOCH": (["slowk", "slowd"], lambda inp, p: (inp["close"].to_numpy(), inp["low"].to_numpy()))}
        )

    def test_fake_stoch_kd_hand_values_and_group_sharing(self):
        dates = days("2024-01-01", 4)
        prices, revenues, ctx = single_stock([10.0, 12.0, 9.0, 15.0], dates, lows=[8.0] * 4)
        params2 = dict(STOCH_PARAMS, fastk_period=9)
        specs = [
            spec("kd", "kd", tblock("STOCH", ["slowk", "slowd"], STOCH_PARAMS, 8)),
            spec("kd2", "kd", tblock("STOCH", ["slowd", "slowk"], STOCH_PARAMS, 8)),
            spec("STOCHslowd", "talib", tblock("STOCH", ["slowd"], STOCH_PARAMS, 8)),
            spec("STOCHslowk", "talib", tblock("STOCH", ["slowk"], params2, 12)),
        ]
        fac = self.stoch_factory()
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, specs, indicator_factory=fac)
        assert_vals(self, col(m, names, "kd"), [2.0, 4.0, 1.0, 7.0])
        assert_vals(self, col(m, names, "kd2"), [2.0, 3.0, 2.5, 4.0])
        assert_vals(self, col(m, names, "STOCHslowd"), [8.0] * 4)
        assert_vals(self, col(m, names, "STOCHslowk"), [10.0, 12.0, 9.0, 15.0])
        self.assertEqual(fac.calls, [("STOCH", STOCH_PARAMS), ("STOCH", params2)])
        self.assertEqual(len(fac.invocations), 2)
        ta = rep["ta"]
        self.assertEqual((ta["group_count"], ta["factory_calls"], ta["call_count"], ta["error_count"]), (2, 2, 2, 0))
        self.assertEqual(ta["groups"][0]["features"], ["kd", "kd2", "STOCHslowd"])
        self.assertEqual(ta["groups"][0]["parameters"], STOCH_PARAMS)
        self.assertEqual(rep["runtime"]["talib"], "injected")

    def test_ta_whole_history_prefilled_inputs(self):
        n = 350
        dates = days("2023-01-01", n)
        rows = [prow("A", d, float(i + 1), volume=1000.0 * (i + 1)) for i, d in enumerate(dates)]
        # B 晚 10 天上市（leading NaN），第 20 天 close 為 NaN（open 不可 NaN，故固定 open）
        rows += [prow("B", d, NAN if i == 20 else 1000.0 + i, open_=1.0) for i, d in enumerate(dates) if i >= 10]
        prices = make_prices(rows)
        revenues = make_revenues(rev_rows("A", [dates[-1]]))
        ctx = make_context(
            start_date="2023-01-01", source_universe=["A", "B"], selected_stocks=["A", "B"], sample_dates=[dates[-1]]
        )
        fac = FakeFactory({"SMA": (["real"], lambda inp, p: inp["close"].to_numpy() * 2.0)})
        specs = [spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}, 2))]
        m, _, names, _ = ff.rebuild(prices, revenues, ctx, specs, indicator_factory=fac)
        self.assertEqual([stock for _, stock, _ in fac.invocations], ["A", "B"])
        seen = {stock: inputs for _, stock, inputs in fac.invocations}
        for stock in ("A", "B"):
            self.assertEqual(sorted(seen[stock]), ["close", "high", "low", "open", "volume"])
            for series in seen[stock].values():
                self.assertEqual(len(series), n)  # 不做 ndays=300 / lookback 裁切
        np.testing.assert_array_equal(seen["A"]["volume"].to_numpy(), np.arange(1, n + 1, dtype=float))
        b_close = seen["B"]["close"].to_numpy()
        self.assertTrue(np.isnan(b_close[:10]).all())
        self.assertFalse(np.isnan(b_close[10:]).any())
        self.assertEqual(b_close[20], b_close[19])
        assert_vals(self, m[:, 0], [700.0, 2.0 * (1000.0 + n - 1)])

    def test_callable_exception_fills_nan_and_is_recorded(self):
        dates = days("2024-01-01", 3)
        prices = make_prices([prow(s, d, 10.0 + i) for s in ("A", "B") for i, d in enumerate(dates)])
        revenues = make_revenues(rev_rows("A", dates))
        ctx = make_context(source_universe=["A", "B", "D"], selected_stocks=["A", "B", "D"], sample_dates=dates)

        def impl(inp, p):
            close = inp["close"]
            if close.name == "B":
                raise ValueError("boom")
            if close.isna().all():
                raise Exception("inputs are all NaN")
            return close.to_numpy(), close.to_numpy() - 1.0

        fac = FakeFactory({"STOCH": (["slowk", "slowd"], impl)})
        specs = [
            spec("STOCHslowk", "talib", tblock("STOCH", ["slowk"], STOCH_PARAMS)),
            spec("kd", "kd", tblock("STOCH", ["slowk", "slowd"], STOCH_PARAMS)),
        ]
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, specs, indicator_factory=fac)
        k = col(m, names, "STOCHslowk").reshape(3, 3)
        assert_vals(self, k[:, 0], [10.0, 11.0, 12.0])
        self.assertTrue(np.isnan(k[:, 1:]).all())
        assert_vals(self, col(m, names, "kd").reshape(3, 3)[:, 0], [1.0, 1.0, 1.0])
        self.assertEqual(
            rep["ta"]["errors"],
            [
                {"function": "STOCH", "parameters": STOCH_PARAMS, "stock_id": "B", "exception_type": "ValueError"},
                {"function": "STOCH", "parameters": STOCH_PARAMS, "stock_id": "D", "exception_type": "Exception"},
            ],
        )
        self.assertEqual((rep["ta"]["call_count"], rep["ta"]["error_count"]), (3, 2))

    def test_keyboard_interrupt_is_not_swallowed(self):
        prices, revenues, ctx = single_stock(CLOSES6, DAYS6)

        def impl(inp, p):
            raise KeyboardInterrupt

        fac = FakeFactory({"SMA": (["real"], impl)})
        with self.assertRaises(KeyboardInterrupt):
            ff.rebuild(prices, revenues, ctx, [spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}))], fac)

    def test_bad_outputs_raise_instead_of_nan(self):
        prices, revenues, ctx = single_stock(CLOSES6, DAYS6)
        sma = [spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}))]
        stoch = [spec("kd", "kd", tblock("STOCH", ["slowk", "slowd"], STOCH_PARAMS))]
        cases = {
            "short": (sma, "SMA", ["real"], lambda inp, p: inp["close"].to_numpy()[:-1]),
            "object": (sma, "SMA", ["real"], lambda inp, p: np.array(["x"] * len(inp["close"]), dtype=object)),
            "bool": (sma, "SMA", ["real"], lambda inp, p: np.ones(len(inp["close"]), dtype=bool)),
            "list_for_single": (sma, "SMA", ["real"], lambda inp, p: [inp["close"].to_numpy()]),
            "2d": (sma, "SMA", ["real"], lambda inp, p: inp["close"].to_numpy().reshape(-1, 1)),
            "count": (stoch, "STOCH", ["slowk", "slowd"], lambda inp, p: [inp["close"].to_numpy()]),
            "not_seq": (stoch, "STOCH", ["slowk", "slowd"], lambda inp, p: inp["close"].to_numpy()),
        }
        for label, (specs, fn, outs, impl) in cases.items():
            with self.subTest(label), self.assertRaises(ff.RebuildError):
                ff.rebuild(prices, revenues, ctx, specs, indicator_factory=FakeFactory({fn: (outs, impl)}))

    def test_multi_output_name_and_integer_output_to_float64(self):
        prices, revenues, ctx = single_stock(CLOSES6, DAYS6)
        fac = FakeFactory(
            {
                "MACD": (
                    ["macd", "macdsignal", "macdhist"],
                    lambda inp, p: [inp["close"].to_numpy(), inp["close"].to_numpy() + 1.0, inp["close"].to_numpy() + 2.0],
                ),
                "HT_TRENDMODE": (["integer"], lambda inp, p: (inp["close"].to_numpy() > 11.0).astype(np.int32)),
            }
        )
        macd_params = {"fastperiod": 12, "slowperiod": 26, "signalperiod": 9}
        specs = [
            spec("MACDmacdsignal", "talib", tblock("MACD", ["macdsignal"], macd_params, 33)),
            spec("HT_TRENDMODE", "talib", tblock("HT_TRENDMODE", ["integer"], {}, 63)),
        ]
        m, _, names, rep = ff.rebuild(prices, revenues, ctx, specs, indicator_factory=fac)
        self.assertEqual(m.dtype, np.float64)
        assert_vals(self, col(m, names, "MACDmacdsignal"), np.array(CLOSES6) + 1.0)
        assert_vals(self, col(m, names, "HT_TRENDMODE"), [0.0, 1.0, 0.0, 1.0, 1.0, 1.0])
        self.assertEqual(rep["ta"]["groups"][0]["used_outputs"], ["macdsignal"])
        self.assertEqual(fac.calls[0], ("MACD", macd_params))


# ---------------------------------------------------------------------------
# 驗證邊界
# ---------------------------------------------------------------------------


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.prices, self.revenues, self.ctx, self.specs = union_fixture()

    def test_invalid_price_and_revenue_tables(self):
        p, r = self.prices, self.revenues

        def with_col(df, name, values):
            out = df.copy()
            out[name] = values
            return out

        nonmidnight = p.copy()
        nonmidnight.loc[0, "date"] = nonmidnight.loc[0, "date"] + pd.Timedelta(hours=1)
        open_nan = p.copy()
        open_nan.loc[1, "open"] = NAN
        bad_sid = with_col(p, "stock_id", pd.Series([1] + list(p["stock_id"][1:]), dtype=object))
        rev_nan = r.copy()
        rev_nan.loc[0, "rev"] = NAN
        a_rows, b_rows = p[p.stock_id == "A"], p[p.stock_id == "B"]
        cases = {
            "not_frame": (p.to_dict(), r),
            "column_order": (p[PRICE_COLS[::-1]], r),
            "volume_int": (with_col(p, "volume", p["volume"].astype("int64")), r),
            "date_tz": (with_col(p, "date", p["date"].dt.tz_localize("UTC")), r),
            "date_unit_s": (with_col(p, "date", p["date"].astype("datetime64[s]")), r),
            "non_midnight": (nonmidnight, r),
            "stock_id_non_str": (bad_sid, r),
            "open_nan": (open_nan, r),
            "duplicate_key": (pd.concat([p.iloc[:1], p]).reset_index(drop=True), r),
            "dates_ascending": (p.sort_values(["stock_id", "date"]).reset_index(drop=True), r),
            "non_contiguous": (pd.concat([a_rows.iloc[:2], b_rows, a_rows.iloc[2:]]).reset_index(drop=True), r),
            "rev_nan": (p, rev_nan),
            "rev_columns": (p, r.rename(columns={"rev": "revenue"})),
        }
        for label, (pp, rr) in cases.items():
            with self.subTest(label), self.assertRaises(ff.RebuildError):
                ff.rebuild(pp, rr, self.ctx, self.specs)
        with self.subTest("unknown_stock"), self.assertRaisesRegex(ff.RebuildError, "source_universe"):
            ff.rebuild(p, r, dict(self.ctx, source_universe=["A", "B", "D"]), self.specs)

    def test_empty_tables_and_no_price_after_filter(self):
        with self.assertRaisesRegex(ff.RebuildError, "no price rows"):
            ff.rebuild(make_prices([]), self.revenues, self.ctx, self.specs)
        old = make_prices([prow("A", "2023-12-01", 1.0)])
        with self.assertRaisesRegex(ff.RebuildError, "no price rows"):
            ff.rebuild(old, self.revenues, self.ctx, self.specs)
        # 空營收表本身合法，但 sample_dates 不在營收日曆內而被拒
        with self.assertRaisesRegex(ff.RebuildError, "revenue calendar"):
            ff.rebuild(self.prices, make_revenues([]), self.ctx, self.specs)

    def test_invalid_context(self):
        c = self.ctx
        no_key = dict(c)
        del no_key["mode"]
        cases = {
            "not_mapping": [c],
            "missing_key": no_key,
            "extra_key": dict(c, realtime=True),
            "schema": dict(c, schema="full-feature-context/2"),
            "start_format": dict(c, start_date="2024/01/01"),
            "start_invalid": dict(c, start_date="2024-02-30"),
            "start_out_of_ns": dict(c, start_date="1500-01-01"),
            "start_after_last_sample": dict(c, start_date="2024-01-07"),
            "mode": dict(c, mode="legacy"),
            "universe_unsorted": dict(c, source_universe=["B", "A", "C", "D"]),
            "universe_dup": dict(c, source_universe=["A", "A", "B", "C", "D"]),
            "universe_tuple": dict(c, source_universe=("A", "B", "C", "D")),
            "selected_empty": dict(c, selected_stocks=[]),
            "selected_dup": dict(c, selected_stocks=["A", "A"]),
            "selected_unknown": dict(c, selected_stocks=["A", "Z"]),
            "selected_non_str": dict(c, selected_stocks=["A", 1]),
            "samples_empty": dict(c, sample_dates=[]),
            "samples_desc": dict(c, sample_dates=["2024-01-04", "2024-01-02"]),
            "samples_dup": dict(c, sample_dates=["2024-01-02", "2024-01-02"]),
            "samples_invalid": dict(c, sample_dates=["2024-13-01"]),
            "revenue_shift_int": dict(c, revenue_shift=0),
            "offset_bool": dict(c, month_offset_days=True),
            "offset_float": dict(c, month_offset_days=1.0),
            "claims_true": dict(c, claims={"point_in_time_verified": True, "cache_provenance_verified": False}),
            "claims_missing": dict(c, claims={"point_in_time_verified": False}),
        }
        for label, ctx in cases.items():
            with self.subTest(label), self.assertRaises(ff.RebuildError):
                ff.rebuild(self.prices, self.revenues, ctx, self.specs)

    def test_invalid_feature_specs(self):
        sma_ok = tblock("SMA", ["real"], {"timeperiod": 3})
        no_lookback = tblock("SMA", ["real"], {"timeperiod": 3})
        del no_lookback["lookback"]
        cases = {
            "empty": [],
            "not_list": spec("pe", "valuation"),
            "missing_talib_key": [{"name": "pe", "family": "valuation"}],
            "dup_name": [spec("pe", "valuation"), spec("pe", "valuation")],
            "name_non_str": [spec(1, "valuation")],
            "unknown_family": [spec("pe", "foo")],
            "acc0": [spec("acc0", "acc")],
            "acc_bare": [spec("acc", "acc")],
            "bias_leading_zero": [spec("bias05", "bias")],
            "mom_bare": [spec("mom", "mom")],
            "rsv_suffix": [spec("rsv5x", "rsv")],
            "valuation_upper": [spec("PE", "valuation")],
            "lagged_lower": [spec("close", "lagged_price")],
            "valuation_with_talib": [spec("pe", "valuation", sma_ok)],
            "acc_with_talib": [spec("acc1", "acc", sma_ok)],
            "sma_without_talib": [spec("sma3", "sma")],
            "sma_period_mismatch": [spec("sma5", "sma", sma_ok)],
            "sma_period_bool": [spec("sma1", "sma", tblock("SMA", ["real"], {"timeperiod": True}))],
            "sma_wrong_function": [spec("sma3", "sma", tblock("EMA", ["real"], {"timeperiod": 3}))],
            "sma_wrong_output": [spec("sma3", "sma", tblock("SMA", ["x"], {"timeperiod": 3}))],
            "kd_wrong_function": [spec("kd", "kd", tblock("MACD", ["slowk", "slowd"], {}))],
            "kd_one_output": [spec("kd", "kd", tblock("STOCH", ["slowk"], STOCH_PARAMS))],
            "talib_two_outputs": [spec("STOCHk", "talib", tblock("STOCH", ["slowk", "slowd"], STOCH_PARAMS))],
            "talib_lower_function": [spec("x", "talib", tblock("stoch", ["slowk"], STOCH_PARAMS))],
            "lookback_negative": [spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}, -1))],
            "lookback_bool": [spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}, True))],
            "lookback_missing": [spec("sma3", "sma", no_lookback)],
            "params_list": [spec("x", "talib", tblock("STOCH", ["slowk"], {}) | {"parameters": [1]})],
            "param_str": [spec("x", "talib", tblock("STOCH", ["slowk"], {"fastk_period": "5"}))],
            "param_nan": [spec("x", "talib", tblock("STOCH", ["slowk"], {"fastk_period": NAN}))],
            "outputs_dup": [spec("x", "talib", tblock("STOCH", ["slowk", "slowk"], STOCH_PARAMS))],
            "output_not_in_factory": [spec("x", "talib", tblock("STOCH", ["fastk"], STOCH_PARAMS))],
        }
        fac = FakeFactory(
            {
                "STOCH": (["slowk", "slowd"], lambda inp, p: (inp["close"].to_numpy(), inp["low"].to_numpy())),
                "SMA": (["real"], lambda inp, p: inp["close"].to_numpy()),
            }
        )
        for label, specs in cases.items():
            with self.subTest(label), self.assertRaises(ff.RebuildError):
                ff.rebuild(self.prices, self.revenues, self.ctx, specs, indicator_factory=fac)
        with self.subTest("factory_not_callable"), self.assertRaises(ff.RebuildError):
            ff.rebuild(self.prices, self.revenues, self.ctx, [spec("sma3", "sma", sma_ok)], indicator_factory=42)
        with self.subTest("factory_bad_names"), self.assertRaises(ff.RebuildError):
            ff.rebuild(
                self.prices, self.revenues, self.ctx, [spec("sma3", "sma", sma_ok)],
                indicator_factory=lambda name, params: ("real", lambda inp: inp["close"].to_numpy()),
            )


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


class ReportTests(unittest.TestCase):
    def test_report_is_strict_json_and_consistent(self):
        prices, revenues, ctx, specs = union_fixture()
        specs = specs + [spec("acc1", "acc"), spec("rsv", "rsv")]
        m, keys, names, rep = ff.rebuild(prices, revenues, ctx, specs)
        text = json.dumps(rep, allow_nan=False)
        self.assertNotIn(os.path.dirname(os.path.abspath(__file__)), text)
        self.assertEqual(rep["schema"], "full-feature-rebuild/1")
        self.assertEqual(rep["status"], "rebuilt_candidate_pit_unverified")
        self.assertEqual(rep["claims"], {"point_in_time_verified": False, "cache_provenance_verified": False})
        self.assertIs(rep["all_requested_features_computed"], True)
        self.assertEqual(rep["shape"], {"rows": 6, "columns": 5, "sample_dates": 3, "selected_stocks": 2})
        self.assertEqual(rep["feature_names"], names)
        self.assertEqual(rep["family_counts"]["lagged_price"], 2)
        self.assertEqual(rep["family_counts"]["talib"], 0)
        self.assertEqual(sum(rep["family_counts"].values()), 5)
        for s in rep["feature_stats"]:
            self.assertEqual(s["finite"] + s["nan"] + s["posinf"] + s["neginf"], 6)
        self.assertEqual(len(keys), m.shape[0])
        self.assertEqual(set(rep["runtime"]), {"python", "numpy", "pandas", "talib", "indicator_factory", "talib_c", "talib_compatibility", "talib_unstable_periods"})
        self.assertEqual(rep["runtime"]["talib_compatibility"], 0)
        self.assertFalse(any(rep["runtime"]["talib_unstable_periods"].values()))
        self.assertEqual(rep["ta"]["group_count"], 0)
        self.assertEqual(rep["context"]["selected_stocks"], ["B", "A"])


if __name__ == "__main__":
    unittest.main()
