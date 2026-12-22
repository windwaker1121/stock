"""frequency.rebuild_at_dates 的合成小資料 unittest。

尚未執行：本檔依規則僅以 Read/Write/Edit 撰寫，未跑任何測試；須由 Codex 在固定容器執行驗收。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import os
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import full_features as ff  # noqa: E402
import frequency as fq  # noqa: E402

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
# 建構工具（與 test_full_features 同形狀，獨立定義）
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


def _empty(value_cols):
    return pd.DataFrame(
        {
            "stock_id": pd.Series([], dtype=object),
            "date": pd.Series([], dtype="datetime64[ns]"),
            **{c: pd.Series([], dtype="float64") for c in value_cols},
        }
    )


def make_prices(rows):
    if not rows:
        return _empty(PRICE_COLS[2:])
    return _finish(pd.DataFrame(rows, columns=PRICE_COLS), PRICE_COLS[2:])


def make_revenues(rows):
    if not rows:
        return _empty(["rev"])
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
    return {"name": name, "family": family, "talib": talib}


def tblock(function, outputs, parameters, lookback=0):
    return {"function": function, "outputs": list(outputs), "parameters": dict(parameters), "lookback": lookback}


def days(start, n):
    return [d.strftime("%Y-%m-%d") for d in pd.date_range(start, periods=n, freq="D")]


def rev_rows(sid, dates, value=1.0):
    return [(sid, d, value) for d in dates]


class FakeFactory:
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


def forbidden_factory(function, parameters):
    raise AssertionError("indicator_factory must not be called")


def fake_ta():
    return FakeFactory(
        {
            "SMA": (["real"], lambda inp, p: inp["close"].to_numpy() * 2.0),
            "STOCH": (["slowk", "slowd"], lambda inp, p: (inp["close"].to_numpy(), inp["low"].to_numpy())),
        }
    )


def col(matrix, names, name):
    return matrix[:, names.index(name)]


def assert_vals(actual, expected):
    np.testing.assert_allclose(
        np.asarray(actual, dtype=float), np.asarray(expected, dtype=float), rtol=1e-12, atol=0, equal_nan=True
    )


def assert_bits(a, b):
    a = np.ascontiguousarray(a, dtype=np.float64)
    b = np.ascontiguousarray(b, dtype=np.float64)
    np.testing.assert_array_equal(a.shape, b.shape)
    np.testing.assert_array_equal(a.view(np.uint64), b.view(np.uint64))


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

# 小型手算：單一股票，平日 10 列（含週末缺口）
PDATES = [
    "2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
    "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12",
]
PCLOSES = [10.0, 12.0, 9.0, 15.0, 15.0, 13.0, 14.0, 16.0, 11.0, 12.0]
WEEKLY_SMALL = ["2024-01-05", "2024-01-07", "2024-01-12"]  # 01-07 為週日


def price_fixture(mode="ascending", rev_dates=("2024-01-01", "2024-01-12")):
    prices = make_prices([prow("A", d, c) for d, c in zip(PDATES, PCLOSES)])
    revenues = make_revenues(rev_rows("A", list(rev_dates)))
    ctx = make_context(start_date="2024-01-01", sample_dates=list(rev_dates), mode=mode)
    return prices, revenues, ctx


PRICE_SPECS = [
    spec("acc1", "acc"),
    spec("acc2", "acc"),
    spec("bias3", "bias"),
    spec("rsv3", "rsv"),
    spec("rsv", "rsv"),
]

# 市場 fixture：A 全期、B 晚上市且有缺值、C 僅一列週六（非 selected）
BDAYS = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-02", "2024-06-28")]
MDATES = ["2024-01-10", "2024-02-10", "2024-03-10", "2024-04-10", "2024-05-10", "2024-06-10"]
A_REV = [100.0, 120.0, 90.0, 180.0, 180.0, 90.0]
B_REV = [("2024-02-10", 50.0), ("2024-04-10", 100.0), ("2024-05-10", 150.0)]
B_FIRST = "2024-01-15"
B_NAN_DAY = "2024-03-14"
INF_DAY = "2024-03-04"
NEG_ZERO_DAY = "2024-06-07"
C_DAY = "2024-03-16"  # 週六
WEEKLY = [d.strftime("%Y-%m-%d") for d in pd.date_range("2024-01-12", "2024-06-10", freq="7D")]
BIWEEKLY = [d.strftime("%Y-%m-%d") for d in pd.date_range("2024-01-12", "2024-06-10", freq="14D")]
NAN_PAYLOAD = np.array([0x7FF800000000BEEF], dtype=np.uint64).view(np.float64)[0]


def a_close(i):
    return 10.0 + (i % 7) + 0.25 * (i % 3)


def b_close(i):
    return 20.0 + 1.5 * (i % 5)


def market_fixture(selected=("B", "A"), mode="ascending"):
    rows = []
    a_closes, b_closes = {}, {}
    for i, d in enumerate(BDAYS):
        c = a_close(i)
        a_closes[d] = c
        pe = -0.0 if d == NEG_ZERO_DAY else (INF if d == INF_DAY else 5.0 + i)
        rows.append(prow("A", d, c, high=c + 1.0, low=c - 1.0, volume=1000.0 * (i + 1), pe=pe, pn=1.0 + i % 4, dy=0.5))
    for i, d in enumerate([d for d in BDAYS if d >= B_FIRST]):
        c = NAN if d == B_NAN_DAY else b_close(i)
        b_closes[d] = c
        pn = NAN_PAYLOAD if i == 0 else 2.0
        rows.append(prow("B", d, c, open_=20.0, high=c + 0.5, low=c - 0.5, volume=500.0, pe=-INF if i == 3 else 8.0, pn=pn))
    rows.append(prow("C", C_DAY, 1.0))
    prices = make_prices(rows)
    revenues = make_revenues(
        list(zip(["A"] * 6, MDATES, A_REV)) + [("A", "2023-12-10", 77.0)] + [("B", d, v) for d, v in B_REV]
    )
    ctx = make_context(
        start_date="2024-01-02",
        source_universe=["A", "B", "C"],
        selected_stocks=list(selected),
        sample_dates=list(MDATES),
        mode=mode,
    )
    return prices, revenues, ctx, a_closes, b_closes


MARKET_SPECS = [
    spec("acc1", "acc"),
    spec("acc3", "acc"),
    spec("bias3", "bias"),
    spec("bias20", "bias"),
    spec("rsv", "rsv"),
    spec("rsv10", "rsv"),
    spec("mom1", "mom"),
    spec("mom2", "mom"),
    spec("mom3", "mom"),
    spec("pe", "valuation"),
    spec("pn", "valuation"),
    spec("dy", "valuation"),
    spec("CLOSE", "lagged_price"),
    spec("VOLUME", "lagged_price"),
    spec("OPEN", "lagged_price"),
]

TA_SPECS = [
    spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}, 2)),
    spec("SMA3real", "talib", tblock("SMA", ["real"], {"timeperiod": 3}, 2)),  # 與 sma3 共用群組
    spec("kd", "kd", tblock("STOCH", ["slowk", "slowd"], STOCH_PARAMS, 8)),
    spec("STOCHslowk", "talib", tblock("STOCH", ["slowk"], STOCH_PARAMS, 8)),  # 與 kd 共用群組
]


def rows_for(matrix, all_dates, n_stocks, wanted):
    cube = matrix.reshape(len(all_dates), n_stocks, matrix.shape[1])
    pos = [all_dates.index(d) for d in wanted]
    return np.ascontiguousarray(cube[pos].reshape(len(wanted) * n_stocks, matrix.shape[1]))


# ---------------------------------------------------------------------------
# 手算
# ---------------------------------------------------------------------------


class HandValueTests(unittest.TestCase):
    def test_price_hand_values_at_weekly_and_weekend_dates(self):
        prices, revenues, ctx = price_fixture()
        m, keys, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, PRICE_SPECS, WEEKLY_SMALL)
        self.assertEqual(keys, [("2024-01-05", "A"), ("2024-01-07", "A"), ("2024-01-12", "A")])
        # 01-05 為第 4 列；週日 01-07 取前一列 01-05；01-12 為第 9 列
        assert_vals(col(m, names, "acc1"), [15 / (9 + 15) * 2, 15 / (9 + 15) * 2, 11 / (16 + 12) * 2])
        assert_vals(col(m, names, "acc2"), [9 / (10 + 15) * 2, 9 / (10 + 15) * 2, 16 / (13 + 12) * 2])
        assert_vals(col(m, names, "bias3"), [15 / 13, 15 / 13, 12 / 13])
        assert_vals(col(m, names, "rsv3"), [1.0, 1.0, 0.2])
        assert_vals(col(m, names, "rsv"), [1.0, 1.0, 0.2])
        labels = rep["sample_labels"]
        self.assertEqual([x["price_label"] for x in labels], ["2024-01-05", "2024-01-05", "2024-01-12"])
        self.assertEqual([x["price_label_age_days"] for x in labels], [0, 2, 0])
        self.assertEqual([x["revenue_label"] for x in labels], ["2024-01-01", "2024-01-01", "2024-01-12"])
        self.assertEqual([x["revenue_label_age_days"] for x in labels], [4, 6, 0])

    def test_price_rows_equal_ff_daily_rebuild_at_label_dates(self):
        prices, revenues, ctx = price_fixture()
        m, _, _, _ = fq.rebuild_at_dates(prices, revenues, ctx, PRICE_SPECS, WEEKLY_SMALL)
        # 價格特徵與營收日曆無關：用每日營收日曆跑 ff.rebuild，取 label 日期列比對
        _, daily_rev, daily_ctx = price_fixture(rev_dates=PDATES)
        md, _, _, _ = ff.rebuild(prices, daily_rev, daily_ctx, PRICE_SPECS)
        expected = rows_for(md, PDATES, 1, ["2024-01-05", "2024-01-05", "2024-01-12"])
        assert_bits(m, expected)

    def test_monthly_mom_hand_values_at_weekly_dates_not_weekly_lag(self):
        prices, revenues, ctx, _, _ = market_fixture()
        req = ["2024-03-15", "2024-03-22", "2024-04-05", "2024-04-12"]
        m, keys, names, _ = fq.rebuild_at_dates(prices, revenues, ctx, [spec("mom1", "mom"), spec("mom2", "mom")], req)
        self.assertEqual(keys[:2], [("2024-03-15", "B"), ("2024-03-15", "A")])
        # A 月營收 100,120,90,180,...：mom1(Mar)=120/100、mom1(Apr)=90/120
        # B 經 ffill：Feb 50, Mar 50, Apr 100 → mom1(Apr)=50/50
        mom1 = col(m, names, "mom1")
        assert_vals(mom1, [NAN, 1.2, NAN, 1.2, NAN, 1.2, 1.0, 0.75])
        assert_vals(col(m, names, "mom2"), [NAN, NAN, NAN, NAN, NAN, NAN, NAN, 1.2])

        # 錯誤做法（先把原始營收週頻 reindex 再算 lag）會給出不同值：證明 lag 不是週數
        rev_a = pd.Series(A_REV, index=pd.DatetimeIndex(MDATES))
        weekly_idx = pd.DatetimeIndex(WEEKLY)
        wrong = (lambda r: (r / r.shift(1)).shift(1))(rev_a.reindex(weekly_idx, method="ffill"))
        a_rows = mom1[1::2]
        for d, got in zip(req, a_rows):
            if pd.Timestamp(d) in weekly_idx and not math.isnan(wrong[pd.Timestamp(d)]):
                self.assertNotEqual(got, wrong[pd.Timestamp(d)], d)
        self.assertEqual(wrong[pd.Timestamp("2024-04-12")], 1.0)
        self.assertEqual(a_rows[3], 0.75)


# ---------------------------------------------------------------------------
# 月頻相容 / 位元一致
# ---------------------------------------------------------------------------


class MonthlyCompatTests(unittest.TestCase):
    def test_monthly_dates_bitwise_equal_ff_rebuild(self):
        prices, revenues, ctx, _, _ = market_fixture()
        specs = MARKET_SPECS + TA_SPECS
        f1, f2 = fake_ta(), fake_ta()
        m, keys, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, specs, list(ctx["sample_dates"]), f1)
        mb, kb, nb, rb = ff.rebuild(prices, revenues, ctx, specs, f2)
        assert_bits(m, mb)
        self.assertEqual(m.dtype, np.float64)
        self.assertEqual(keys, kb)
        self.assertEqual(names, nb)
        self.assertEqual(rep["feature_stats"], rb["feature_stats"])
        self.assertEqual((rep["ta"]["group_count"], rep["ta"]["call_count"], rep["ta"]["error_count"]),
                         (rb["ta"]["group_count"], rb["ta"]["call_count"], rb["ta"]["error_count"]))
        self.assertEqual(f1.calls, f2.calls)

    def test_signed_zero_inf_and_nan_bits_preserved_like_ff(self):
        prices, revenues, ctx, _, _ = market_fixture(selected=("A", "B"))
        specs = [spec("pe", "valuation"), spec("pn", "valuation")]
        m, _, names, _ = fq.rebuild_at_dates(prices, revenues, ctx, specs, [NEG_ZERO_DAY, "2024-06-09"])
        pe = col(m, names, "pe")
        self.assertEqual(pe[0], 0.0)
        self.assertTrue(np.signbit(pe[0]))  # A 在 06-07 的 -0.0
        self.assertTrue(np.signbit(pe[2]))  # 週日 06-09 取 06-07 列，仍為 -0.0
        mb, _, _, _ = ff.rebuild(prices, revenues, ctx, specs)
        mf, _, _, _ = fq.rebuild_at_dates(prices, revenues, ctx, specs, list(MDATES))
        assert_bits(mf, mb)
        m2, _, names2, rep2 = fq.rebuild_at_dates(prices, revenues, ctx, specs, ["2024-01-18", INF_DAY])
        # rows: (01-18,A), (01-18,B), (03-04,A), (03-04,B)；B 第 4 個交易日 (01-18) pe=-inf
        self.assertEqual(col(m2, names2, "pe")[1], -INF)
        self.assertEqual(col(m2, names2, "pe")[2], INF)
        stats = {s["name"]: s for s in rep2["feature_stats"]}
        self.assertEqual((stats["pe"]["posinf"], stats["pe"]["neginf"]), (1, 1))


# ---------------------------------------------------------------------------
# 取樣語意
# ---------------------------------------------------------------------------


class SamplingTests(unittest.TestCase):
    def test_sample_before_first_price_source_is_nan_with_none_label(self):
        prices = make_prices([prow("A", d, c) for d, c in zip(PDATES[2:], PCLOSES[2:])])  # 自 01-03 起
        revenues = make_revenues(rev_rows("A", ["2024-01-01", "2024-01-12"]))
        ctx = make_context(start_date="2024-01-01", sample_dates=["2024-01-01", "2024-01-12"])
        req = ["2024-01-01", "2024-01-02", "2024-01-03"]
        m, _, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, [spec("bias3", "bias"), spec("mom1", "mom")], req)
        assert_vals(col(m, names, "bias3"), [NAN, NAN, 1.0])
        self.assertTrue(np.isnan(col(m, names, "mom1")).all())
        labels = rep["sample_labels"]
        self.assertEqual([x["price_label"] for x in labels], [None, None, "2024-01-03"])
        self.assertEqual([x["price_label_age_days"] for x in labels], [None, None, 0])
        self.assertEqual([x["revenue_label"] for x in labels], ["2024-01-01"] * 3)
        self.assertEqual([x["revenue_label_age_days"] for x in labels], [0, 1, 2])
        self.assertEqual(rep["source_calendars"]["prices"], {"count": 8, "first": "2024-01-03", "last": "2024-01-12"})
        json.dumps(rep, allow_nan=False)

    def test_labels_are_global_calendar_not_issuer_staleness(self):
        prices, revenues, ctx, a_closes, _ = market_fixture()
        req = ["2024-03-15", C_DAY, "2024-03-17"]
        m, _, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, [spec("CLOSE", "lagged_price")], req)
        labels = rep["sample_labels"]
        # C（非 selected）只在週六有一列，但全域日曆仍以它為 label
        self.assertEqual([x["price_label"] for x in labels], ["2024-03-15", C_DAY, C_DAY])
        self.assertEqual([x["price_label_age_days"] for x in labels], [0, 0, 1])
        self.assertEqual([x["revenue_label"] for x in labels], ["2024-03-10"] * 3)
        self.assertEqual([x["revenue_label_age_days"] for x in labels], [5, 6, 7])
        a = col(m, names, "CLOSE")[1::2]
        # label 為 03-16，但 A 的值其實是 03-15 收盤（ffill 舊值）
        self.assertEqual(a[1], a_closes["2024-03-15"])
        self.assertEqual(a[2], a_closes["2024-03-15"])
        self.assertEqual(a[0], a_closes["2024-03-14"])

    def test_missing_data_preserved_not_filled(self):
        prices, revenues, ctx, a_closes, b_closes = market_fixture()
        req = ["2024-01-12", "2024-03-15"]
        specs = [spec("CLOSE", "lagged_price"), spec("bias3", "bias"), spec("mom1", "mom"), spec("pn", "valuation")]
        m, _, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, specs, req)
        rows = m.reshape(2, 2, len(specs))  # (date, [B, A], feature)
        self.assertTrue(np.isnan(rows[0, 0]).all())  # B 尚未上市：無人工補值
        # B 在 03-14 close 缺值，被 ffill 為 03-13；CLOSE=shift(1) 於 03-15 → 03-13 收盤
        self.assertTrue(math.isnan(b_closes[B_NAN_DAY]))
        self.assertEqual(rows[1, 0, names.index("CLOSE")], b_closes["2024-03-13"])
        self.assertEqual(rows[1, 1, names.index("CLOSE")], a_closes["2024-03-14"])
        for j, s in enumerate(rep["feature_stats"]):
            c = m[:, j]
            self.assertEqual(
                (s["finite"], s["nan"], s["posinf"], s["neginf"]),
                (int(np.isfinite(c).sum()), int(np.isnan(c).sum()), int(np.isposinf(c).sum()), int(np.isneginf(c).sum())),
            )
            self.assertEqual(s["finite"] + s["nan"] + s["posinf"] + s["neginf"], 4)

    def test_selected_order_controls_row_minor_order(self):
        prices, revenues, ctx, _, _ = market_fixture(selected=("B", "A"))
        m1, k1, _, _ = fq.rebuild_at_dates(prices, revenues, ctx, MARKET_SPECS, WEEKLY[:5])
        p2, r2, ctx2, _, _ = market_fixture(selected=("A", "B"))
        m2, k2, _, _ = fq.rebuild_at_dates(p2, r2, ctx2, MARKET_SPECS, WEEKLY[:5])
        self.assertEqual(k1[:2], [(WEEKLY[0], "B"), (WEEKLY[0], "A")])
        self.assertEqual(k2[:2], [(WEEKLY[0], "A"), (WEEKLY[0], "B")])
        swapped = m2.reshape(5, 2, -1)[:, ::-1, :].reshape(10, -1)
        assert_bits(m1, swapped)

    def test_feature_order_follows_specs(self):
        prices, revenues, ctx, _, _ = market_fixture()
        m, _, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, MARKET_SPECS, WEEKLY)
        m2, _, names2, rep2 = fq.rebuild_at_dates(prices, revenues, ctx, MARKET_SPECS[::-1], WEEKLY)
        self.assertEqual(names, [s["name"] for s in MARKET_SPECS])
        self.assertEqual(names2, names[::-1])
        self.assertEqual(rep2["feature_names"], names2)
        assert_bits(m2, m[:, ::-1])

    def test_union_subset_and_prefix_consistency(self):
        prices, revenues, ctx, _, _ = market_fixture()
        specs = MARKET_SPECS + TA_SPECS
        union = sorted(set(WEEKLY) | set(BIWEEKLY) | set(MDATES))
        mu, ku, _, _ = fq.rebuild_at_dates(prices, revenues, ctx, specs, union, fake_ta())
        self.assertEqual(len(ku), len(union) * 2)
        for label, sched in {
            "weekly": WEEKLY,
            "biweekly": BIWEEKLY,
            "monthly": MDATES,
            "prefix": union[:7],
            "single": [union[-1]],
        }.items():
            with self.subTest(label):
                ms, ks, _, _ = fq.rebuild_at_dates(prices, revenues, ctx, specs, list(sched), fake_ta())
                assert_bits(ms, rows_for(mu, union, 2, sched))
                self.assertEqual(ks, [(d, s) for d in sched for s in ("B", "A")])
        mb, _, _, _ = ff.rebuild(prices, revenues, ctx, specs, fake_ta())
        assert_bits(rows_for(mu, union, 2, MDATES), mb)

    def test_inputs_and_ff_module_not_mutated(self):
        prices, revenues, ctx, _, _ = market_fixture()
        specs = MARKET_SPECS + TA_SPECS
        req = list(WEEKLY)
        before = (prices.copy(deep=True), revenues.copy(deep=True), copy.deepcopy(ctx), copy.deepcopy(specs), list(req))
        ff_attrs = {k: id(v) for k, v in vars(ff).items()}
        _, _, _, rep = fq.rebuild_at_dates(prices, revenues, ctx, specs, req, fake_ta())
        pd.testing.assert_frame_equal(prices, before[0])
        pd.testing.assert_frame_equal(revenues, before[1])
        self.assertEqual(ctx, before[2])
        self.assertEqual(specs, before[3])
        self.assertEqual(req, before[4])
        self.assertEqual({k: id(v) for k, v in vars(ff).items()}, ff_attrs)
        # report 是新物件；修改它不影響輸入
        self.assertIsNot(rep["base_context"], ctx)
        self.assertIsNot(rep["sample_dates"], req)
        rep["base_context"]["selected_stocks"].append("Z")
        rep["base_context"]["claims"]["point_in_time_verified"] = True
        rep["sample_dates"].append("2099-01-01")
        self.assertEqual(ctx, before[2])
        self.assertEqual(req, before[4])


# ---------------------------------------------------------------------------
# 拒絕
# ---------------------------------------------------------------------------


class RejectionTests(unittest.TestCase):
    def setUp(self):
        self.prices, self.revenues, self.ctx, _, _ = market_fixture()
        self.ta_specs = [TA_SPECS[0]]

    def assert_rejected_early(self, ctx, sample_dates, specs=None, regex=None):
        specs = self.ta_specs if specs is None else specs
        with mock.patch.object(ff, "_build_frames", side_effect=AssertionError("frames built")):
            if regex is None:
                with self.assertRaises(ff.RebuildError):
                    fq.rebuild_at_dates(self.prices, self.revenues, ctx, specs, sample_dates, forbidden_factory)
            else:
                with self.assertRaisesRegex(ff.RebuildError, regex):
                    fq.rebuild_at_dates(self.prices, self.revenues, ctx, specs, sample_dates, forbidden_factory)

    def test_profile_and_context_rejected_before_factory(self):
        c = self.ctx
        no_mode = dict(c)
        del no_mode["mode"]
        cases = {
            "revenue_shift": (dict(c, revenue_shift=True), "revenue_shift"),
            "offset_positive": (dict(c, month_offset_days=5), "month_offset_days"),
            "offset_negative": (dict(c, month_offset_days=-1), "month_offset_days"),
            "offset_bool": (dict(c, month_offset_days=False), None),
            "offset_float": (dict(c, month_offset_days=0.0), None),
            "not_mapping": ([c], None),
            "missing_key": (no_mode, None),
            "extra_key": (dict(c, sample_frequency="weekly"), None),
            "mode": (dict(c, mode="weekly"), None),
            "claims_true": (dict(c, claims={"point_in_time_verified": True, "cache_provenance_verified": False}), None),
        }
        for label, (ctx, regex) in cases.items():
            with self.subTest(label):
                self.assert_rejected_early(ctx, ["2024-03-15"], regex=regex)

    def test_sample_dates_rejected_before_frames_and_factory(self):
        class S(str):
            pass

        cases = {
            "tuple": ("2024-03-15",),
            "string": "2024-03-15",
            "empty": [],
            "none": None,
            "str_subclass": [S("2024-03-15")],
            "bool": [True],
            "int": [20240315],
            "timestamp_obj": [pd.Timestamp("2024-03-15")],
            "date_obj": [dt.date(2024, 3, 15)],
            "datetime_str": ["2024-03-15T00:00:00"],
            "space_time": ["2024-03-15 00:00"],
            "tz_str": ["2024-03-15+08:00"],
            "zulu": ["2024-03-15Z"],
            "slash": ["2024/03/15"],
            "invalid_day": ["2024-02-30"],
            "duplicate": ["2024-03-15", "2024-03-15"],
            "reverse": ["2024-03-22", "2024-03-15"],
            "before_first_base": ["2024-01-09"],
            "after_last_base": ["2024-06-11"],
            "nested": [["2024-03-15"]],
        }
        for label, value in cases.items():
            with self.subTest(label):
                self.assert_rejected_early(self.ctx, value)

    def test_sample_before_start_date_rejected(self):
        ctx = dict(self.ctx, start_date="2024-01-12")  # 基準首日 01-10 早於 start
        self.assert_rejected_early(ctx, ["2024-01-11"], regex="start_date")
        self.assert_rejected_early(ctx, ["2024-01-10"], regex="start_date")

    def test_date_count_and_cell_bounds_rejected_before_factory(self):
        universe = [f"S{i:04d}" for i in range(500)]
        ctx = make_context(
            start_date="2020-01-01",
            source_universe=universe,
            selected_stocks=list(universe),
            sample_dates=["2020-01-01", "2025-12-31"],
        )
        req2000 = days("2020-01-01", 2000)
        specs51 = [spec(f"acc{i}", "acc") for i in range(1, 52)]  # 2000*500*51 > 50_000_000
        with mock.patch.object(ff, "_build_frames", side_effect=AssertionError("frames built")):
            with self.assertRaisesRegex(ff.RebuildError, "cells"):
                fq.rebuild_at_dates(self.prices, self.revenues, ctx, specs51, req2000, forbidden_factory)
            with self.assertRaisesRegex(ff.RebuildError, "2000"):
                fq.rebuild_at_dates(self.prices, self.revenues, ctx, specs51[:1], days("2020-01-01", 2001), forbidden_factory)
        self.assertEqual(fq.MAX_OUTPUT_CELLS, 50_000_000)
        self.assertEqual(fq.MAX_SAMPLE_DATES, 2000)

    def test_invalid_specs_and_tables_rejected_before_factory(self):
        with mock.patch.object(ff, "_build_frames", side_effect=AssertionError("frames built")):
            with self.assertRaises(ff.RebuildError):
                fq.rebuild_at_dates(self.prices, self.revenues, self.ctx, [], ["2024-03-15"], forbidden_factory)
            with self.assertRaises(ff.RebuildError):
                fq.rebuild_at_dates(self.prices, self.revenues, self.ctx, [spec("acc", "acc")], ["2024-03-15"], forbidden_factory)
            bad = self.prices.copy()
            bad["volume"] = bad["volume"].astype("float32")
            with self.assertRaises(ff.RebuildError):
                fq.rebuild_at_dates(bad, self.revenues, self.ctx, self.ta_specs, ["2024-03-15"], forbidden_factory)
            with self.assertRaises(ff.RebuildError):
                fq.rebuild_at_dates(self.prices, self.revenues, self.ctx, self.ta_specs, ["2024-03-15"], 42)

    def test_empty_sources_rejected(self):
        with self.assertRaisesRegex(ff.RebuildError, "no price rows"):
            fq.rebuild_at_dates(make_prices([]), self.revenues, self.ctx, MARKET_SPECS, ["2024-03-15"])
        old = make_prices([prow("A", "2023-12-01", 1.0)])
        with self.assertRaisesRegex(ff.RebuildError, "no price rows"):
            fq.rebuild_at_dates(old, self.revenues, self.ctx, MARKET_SPECS, ["2024-03-15"])
        with self.assertRaisesRegex(ff.RebuildError, "revenue calendar"):
            fq.rebuild_at_dates(self.prices, make_revenues([]), self.ctx, MARKET_SPECS, ["2024-03-15"])
        # 營收存在但缺少基準 sample date（舊月頻 context 相容性仍檢查）
        partial = make_revenues(list(zip(["A"] * 5, MDATES[:5], A_REV[:5])))
        with self.assertRaisesRegex(ff.RebuildError, "revenue calendar"):
            fq.rebuild_at_dates(self.prices, partial, self.ctx, MARKET_SPECS, ["2024-03-15"])


class IndexDirectionTests(unittest.TestCase):
    def singleton(self, mode):
        dates = days("2024-01-01", 5)
        prices = make_prices([prow("A", d, 10.0 + i) for i, d in enumerate(dates)])
        revenues = make_revenues(rev_rows("A", ["2024-01-01"]))
        ctx = make_context(mode=mode, start_date="2024-01-01", sample_dates=["2024-01-01"])
        return prices, revenues, ctx

    def test_descending_singleton_candidate_index_rejected(self):
        # 單一股票 candidate_legacy 不排序：遞減索引 + ffill 會往未來方向填，必須拒絕
        prices, revenues, ctx = self.singleton("candidate_legacy")
        with self.assertRaisesRegex(ff.RebuildError, "ascending"):
            fq.rebuild_at_dates(prices, revenues, ctx, [spec("bias3", "bias")], ["2024-01-01"])

    def test_ascending_fixture_accepted(self):
        prices, revenues, ctx = self.singleton("ascending")
        m, _, _, rep = fq.rebuild_at_dates(prices, revenues, ctx, [spec("bias3", "bias")], ["2024-01-01"])
        assert_vals(m[:, 0], [1.0])
        self.assertEqual(rep["source_calendars"]["prices"], {"count": 5, "first": "2024-01-01", "last": "2024-01-05"})
        self.assertEqual(rep["base_context"]["mode"], "ascending")

    def test_candidate_legacy_with_sorted_union_accepted_and_equal(self):
        prices, revenues, ctx, _, _ = market_fixture(mode="candidate_legacy")
        p2, r2, ctx2, _, _ = market_fixture(mode="ascending")
        m1, _, _, rep = fq.rebuild_at_dates(prices, revenues, ctx, MARKET_SPECS, WEEKLY)
        m2, _, _, _ = fq.rebuild_at_dates(p2, r2, ctx2, MARKET_SPECS, WEEKLY)
        assert_bits(m1, m2)
        self.assertEqual(rep["base_context"]["mode"], "candidate_legacy")

    def test_feature_index_direction_check(self):
        desc = pd.DataFrame({"A": [1.0, 2.0]}, index=pd.DatetimeIndex(["2024-01-02", "2024-01-01"]))
        dup = pd.DataFrame({"A": [1.0, 2.0]}, index=pd.DatetimeIndex(["2024-01-01", "2024-01-01"]))
        nonmono = pd.DataFrame({"A": [1.0, 2.0, 3.0]}, index=pd.DatetimeIndex(["2024-01-01", "2024-01-03", "2024-01-02"]))
        for label, frame in {"desc": desc, "dup": dup, "nonmono": nonmono}.items():
            with self.subTest(label), self.assertRaisesRegex(ff.RebuildError, "ascending"):
                fq._require_feature_index(frame, "x")
        empty = pd.DataFrame({"A": pd.Series([], dtype=float)}, index=pd.DatetimeIndex([]))
        fq._require_feature_index(empty, "x")
        fq._require_feature_index(desc.iloc[:1], "x")
        # 空 feature frame 經 ff._sample 得 NaN（不補值）
        out = ff._sample(empty, pd.DatetimeIndex(["2024-01-01"]), "x", ["A"])
        self.assertTrue(np.isnan(out).all())

    def test_sliced_descending_singleton_feature_index_accepted(self):
        # 從遞減索引切出的單列可能沿用 is_monotonic_increasing=False 的 metadata；單列仍須接受
        desc = pd.DataFrame({"A": [1.0, 2.0]}, index=pd.DatetimeIndex(["2024-01-02", "2024-01-01"]))
        long_desc = pd.DataFrame(
            {"A": np.arange(5, dtype=float)}, index=pd.DatetimeIndex(days("2024-01-01", 5)[::-1])
        )
        self.assertFalse(long_desc.index.is_monotonic_increasing)  # 先觸發遞減 metadata 快取
        # 明確 Timestamp 端點：避免字串 partial-date 切片上界語意；遞減索引首列即 01-05 → 恰一列
        label_slice = long_desc.loc[: pd.Timestamp("2024-01-05")]
        self.assertTrue(label_slice.index.equals(pd.DatetimeIndex(["2024-01-05"])))
        cases = {
            "head": desc.iloc[:1],
            "tail": desc.iloc[1:],
            "long_head": long_desc.iloc[:1],
            "long_mid": long_desc.iloc[2:3],
            "label_slice": label_slice,
        }
        for label, frame in cases.items():
            with self.subTest(label):
                self.assertEqual(len(frame.index), 1)
                fq._require_feature_index(frame, "x")
                fq._require_ascending(frame.index, "x")
        # 兩列以上的遞減切片仍拒絕
        with self.assertRaisesRegex(ff.RebuildError, "ascending"):
            fq._require_feature_index(long_desc.iloc[1:3], "x")

    def test_source_calendar_guard_still_rejects_truncated_singleton(self):
        # 單列通過方向檢查，但完整來源日曆相等檢查仍拒絕被截斷的 candidate 索引
        dates = days("2024-01-01", 5)
        df = make_prices([prow("A", d, 10.0 + i) for i, d in enumerate(dates)])
        start64 = np.datetime64("2024-01-01", "ns")
        truncated = pd.DatetimeIndex(dates[::-1])[-1:]  # 遞減索引 [start_date:] 後只剩 01-01
        with self.assertRaisesRegex(ff.RebuildError, "ascending unique filtered source calendar"):
            fq._require_source_calendar(truncated, df, start64, "prices")
        with self.assertRaisesRegex(ff.RebuildError, "ascending"):
            fq._require_source_calendar(pd.DatetimeIndex(dates[::-1]), df, start64, "prices")
        fq._require_source_calendar(pd.DatetimeIndex(dates), df, start64, "prices")
        # 來源本身只有一個日期時，單列（即使切自遞減索引）等於完整日曆 → 接受
        one = make_revenues(rev_rows("A", ["2024-01-01"]))
        sliced = pd.DatetimeIndex(["2024-01-02", "2024-01-01"])[1:]
        fq._require_source_calendar(sliced, one, start64, "revenues")
        with self.assertRaisesRegex(ff.RebuildError, "source calendar"):
            fq._require_source_calendar(pd.DatetimeIndex(["2024-01-02"]), one, start64, "revenues")


# ---------------------------------------------------------------------------
# TA
# ---------------------------------------------------------------------------


class FakeTaTests(unittest.TestCase):
    def test_shared_groups_full_calendar_inputs_and_ff_equivalence(self):
        prices, revenues, ctx, _, _ = market_fixture()
        f1, f2 = fake_ta(), fake_ta()
        m, _, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, TA_SPECS, WEEKLY, f1)
        ff.rebuild(prices, revenues, ctx, TA_SPECS, f2)
        self.assertEqual(f1.calls, [("SMA", {"timeperiod": 3}), ("STOCH", STOCH_PARAMS)])
        self.assertEqual(f1.calls, f2.calls)
        self.assertEqual([(fn, s) for fn, s, _ in f1.invocations], [("SMA", "B"), ("SMA", "A"), ("STOCH", "B"), ("STOCH", "A")])
        self.assertEqual(
            (rep["ta"]["group_count"], rep["ta"]["call_count"], rep["ta"]["error_count"], rep["ta"]["errors"]),
            (2, 4, 0, []),
        )
        calendar = pd.DatetimeIndex(sorted(set(BDAYS) | {C_DAY}))
        self.assertEqual(rep["source_calendars"]["prices"]["count"], len(calendar))
        for (fn1, s1, in1), (fn2, s2, in2) in zip(f1.invocations, f2.invocations):
            self.assertEqual((fn1, s1), (fn2, s2))
            for k in ff.TA_INPUT_KEYS:
                self.assertTrue(in1[k].index.equals(calendar))  # 全來源日曆，非週頻裁切
                pd.testing.assert_series_equal(in1[k], in2[k])
        # sma3 與 SMA3real 共用群組 → 值相同；kd = slowk - slowd = close - low
        assert_bits(col(m, names, "sma3"), col(m, names, "SMA3real"))
        a = slice(1, None, 2)
        assert_vals(col(m, names, "kd")[a], [1.0] * len(WEEKLY))

    def test_cached_group_disposal_order_matches_ff(self):
        prices, revenues, ctx, _, _ = market_fixture()
        specs = [TA_SPECS[0], spec("acc1", "acc"), TA_SPECS[2], TA_SPECS[1], TA_SPECS[3]]
        f1, f2 = fake_ta(), fake_ta()
        m, _, _, _ = fq.rebuild_at_dates(prices, revenues, ctx, specs, list(MDATES), f1)
        mb, _, _, _ = ff.rebuild(prices, revenues, ctx, specs, f2)
        assert_bits(m, mb)
        self.assertEqual(len(f1.invocations), len(f2.invocations))
        self.assertEqual(len(f1.invocations), 4)


@unittest.skipUnless(HAVE_TALIB, "TA-Lib not importable")
class RealTalibTests(unittest.TestCase):
    def test_real_sma_hand_values_at_weekly_dates(self):
        prices, revenues, ctx = price_fixture()
        specs = [
            spec("sma2", "sma", tblock("SMA", ["real"], {"timeperiod": 2}, 1)),
            spec("sma3", "sma", tblock("SMA", ["real"], {"timeperiod": 3}, 2)),
        ]
        m, _, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, specs, WEEKLY_SMALL)
        assert_vals(col(m, names, "sma2"), [15.0, 15.0, 11.5])
        assert_vals(col(m, names, "sma3"), [13.0, 13.0, 13.0])
        self.assertEqual(rep["runtime"], ff._runtime(False))
        self.assertNotEqual(rep["runtime"]["talib"], "injected")
        self.assertEqual(rep["ta"]["error_count"], 0)

    def test_real_shared_sma_stoch_groups_monthly_bitwise_and_weekly_subset(self):
        prices, revenues, ctx, _, _ = market_fixture()
        mm, _, _, rep = fq.rebuild_at_dates(prices, revenues, ctx, TA_SPECS, list(MDATES))
        mb, _, _, rb = ff.rebuild(prices, revenues, ctx, TA_SPECS)
        assert_bits(mm, mb)
        self.assertEqual(rep["ta"]["group_count"], 2)
        self.assertEqual(rep["ta"]["call_count"], 4)
        self.assertEqual(rep["ta"]["errors"], rb["ta"]["errors"])
        union = sorted(set(WEEKLY) | set(MDATES))
        mu, _, names, _ = fq.rebuild_at_dates(prices, revenues, ctx, TA_SPECS, union)
        assert_bits(rows_for(mu, union, 2, MDATES), mb)
        assert_bits(col(mu, names, "sma3"), col(mu, names, "SMA3real"))


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


class ReportTests(unittest.TestCase):
    def test_report_keys_json_claims_and_labels(self):
        prices, revenues, ctx, _, _ = market_fixture()
        specs = MARKET_SPECS + TA_SPECS
        m, keys, names, rep = fq.rebuild_at_dates(prices, revenues, ctx, specs, WEEKLY, fake_ta())
        json.dumps(rep, allow_nan=False)
        self.assertEqual(
            list(rep),
            [
                "schema", "profile", "status", "runtime", "base_context", "sample_dates", "shape",
                "feature_names", "feature_stats", "source_calendars", "sample_labels", "ta", "claims", "notes",
            ],
        )
        self.assertEqual(rep["schema"], "frequency-feature-report/1")
        self.assertEqual(rep["profile"], "research_approx")
        self.assertEqual(rep["status"], "computed_label_sampled_features")
        self.assertEqual(rep["runtime"], ff._runtime(True))
        self.assertEqual(rep["base_context"], ctx)
        self.assertEqual(rep["sample_dates"], WEEKLY)
        self.assertEqual(
            rep["shape"], {"rows": len(WEEKLY) * 2, "columns": len(specs), "sample_dates": len(WEEKLY), "selected_stocks": 2}
        )
        self.assertEqual(m.shape, (len(WEEKLY) * 2, len(specs)))
        self.assertEqual(len(keys), m.shape[0])
        self.assertEqual(rep["feature_names"], names)
        self.assertEqual([s["name"] for s in rep["feature_stats"]], names)
        self.assertEqual(
            rep["source_calendars"],
            {
                "prices": {"count": len(BDAYS) + 1, "first": BDAYS[0], "last": BDAYS[-1]},
                "revenues": {"count": 6, "first": MDATES[0], "last": MDATES[-1]},
            },
        )
        self.assertEqual(len(rep["sample_labels"]), len(WEEKLY))
        self.assertEqual(
            set(rep["sample_labels"][0]),
            {"sample_date", "price_label", "revenue_label", "price_label_age_days", "revenue_label_age_days"},
        )
        for lab, d in zip(rep["sample_labels"], WEEKLY):
            self.assertEqual(lab["sample_date"], d)
            self.assertLessEqual(lab["price_label"], d)
            self.assertLessEqual(lab["revenue_label"], d)
            self.assertGreaterEqual(lab["price_label_age_days"], 0)
        self.assertEqual(set(rep["ta"]), {"group_count", "call_count", "error_count", "errors"})
        self.assertEqual(
            rep["claims"],
            {
                "point_in_time_verified": False,
                "cache_provenance_verified": False,
                "execution_backtest_performed": False,
                "training_out_of_sample_verified": False,
            },
        )
        self.assertTrue(rep["notes"])
        self.assertTrue(all(type(n) is str and n for n in rep["notes"]))
        text = " ".join(rep["notes"]).lower()
        for needle in ("candidate", "private", "calendar-level", "no model", "executed", "profitability"):
            self.assertIn(needle, text)
        self.assertNotIn(os.path.dirname(os.path.abspath(__file__)), json.dumps(rep))


if __name__ == "__main__":
    unittest.main()
