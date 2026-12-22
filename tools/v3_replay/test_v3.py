import math
import os
import tempfile
import unittest

import numpy as np
import pandas as pd

import replay_v3 as rv

T = pd.Timestamp
quiet = lambda *a, **k: None


class Selection(unittest.TestCase):
    def test_ties_kept_in_original_order(self):
        self.assertEqual(rv.select_top2([1., 3., 2., 3.]).tolist(), [False, True, False, True])
        self.assertEqual(rv.select_top2([5., 4., 4., 1.]).tolist(), [True, True, True, False])
        self.assertEqual(rv.select_top2(np.float32([2, 2, 2])).tolist(), [True] * 3)

    def test_single_row_rejected(self):
        with self.assertRaises(rv.ReplayError):
            rv.select_top2([1.0])


class Dates(unittest.TestCase):
    idx = pd.DatetimeIndex(['2020-01-02', '2020-01-03', '2020-01-06'])

    def both(self, sig):
        a = rv.trade_anchor(T(sig))
        return rv.sell_date(a, self.idx), rv.buy_date(a, self.idx)

    def test_anchor_is_one_calendar_day(self):
        self.assertEqual(rv.trade_anchor(T('2020-01-31')), T('2020-02-01'))

    def test_weekday_sell_on_signal_buy_next(self):
        # Thursday signal that is a trading day: sell its close, buy the next trading day
        self.assertEqual(self.both('2020-01-02'), (T('2020-01-02'), (T('2020-01-03'), False)))

    def test_friday_weekend_gap(self):
        expect = (T('2020-01-03'), (T('2020-01-06'), False))
        for sig in ('2020-01-03', '2020-01-04', '2020-01-05'):     # Fri, Sat, Sun
            self.assertEqual(self.both(sig), expect)

    def test_clamp_at_end(self):
        self.assertEqual(self.both('2020-01-06'), (T('2020-01-06'), (T('2020-01-06'), True)))
        self.assertEqual(self.both('2020-02-01'), (T('2020-01-06'), (T('2020-01-06'), True)))
        # signal one day before the last trading day is not a clamp
        idx = pd.DatetimeIndex(['2020-01-02', '2020-01-03', '2020-01-06', '2020-01-07'])
        self.assertEqual(rv.buy_date(rv.trade_anchor(T('2020-01-06')), idx), (T('2020-01-07'), False))

    def test_impossible_calendar_rejected(self):
        with self.assertRaises(rv.ReplayError):
            rv.sell_date(rv.trade_anchor(T('2020-01-01')), self.idx)   # nothing <= signal; legacy loops forever
        for bad in (['2020-02-30'], ['2020-02-03', '2020-01-01'], ['2020-01-01', '2020-01-01']):
            with self.assertRaises(rv.ReplayError):
                rv.parse_dates(bad, 'x')

    def test_label_shift_then_bfill(self):
        idx = pd.to_datetime(['2020-01-02', '2020-01-03', '2020-01-06', '2020-01-07', '2020-02-03', '2020-02-04'])
        op = pd.DataFrame({'A': [10., 11., 12., 13., 20., 21.]}, index=idx)
        lab = rv.labels(op, pd.DatetimeIndex(['2020-01-04', '2020-02-03']))
        self.assertEqual(lab[0, 0], 21. / 13.)              # bfill-first would give 20/12
        self.assertTrue(math.isnan(lab[1, 0]))              # last label missing is allowed


class Compat(unittest.TestCase):
    def test_missing_label_allowed_only_without_next_open(self):
        idx = pd.to_datetime(['2020-01-02', '2020-01-03', '2020-01-06', '2020-01-07', '2020-02-03', '2020-02-04'])
        op = pd.DataFrame({'A': [10., 11., 12., 13., 20., 21.],
                           'B': [np.nan, np.nan, 12., 13., 20., 21.]}, index=idx)
        sd = pd.DatetimeIndex(['2020-01-02', '2020-01-06', '2020-02-03', '2020-02-10'])
        lab, ok = rv.labels(op, sd), rv.label_nan_allowed(op, sd)
        self.assertTrue(math.isnan(lab[0, 1]) and not ok[0, 1])     # unexpected: next sample has data
        self.assertTrue(np.isfinite(lab[0, 0]) and np.isfinite(lab[1, 0]))
        self.assertTrue(math.isnan(lab[2, 0]) and ok[2, 0])         # next sample beyond last trading day
        self.assertTrue(math.isnan(lab[3, 0]) and ok[3, 0])         # last sample

    def test_align_prices_missing_stock(self):
        idx = pd.to_datetime(['2020-01-02', '2020-01-03'])
        o = pd.DataFrame({'A': [1., 2.], '0050': [3., 4.]}, index=idx)
        a, b, miss = rv.align_prices(o, o.copy(), ['A', 'Z'], {'A'})
        self.assertEqual(list(a.columns), ['A', 'Z', '0050'])
        self.assertEqual(miss, ['Z'])
        self.assertTrue(a['Z'].isnull().all() and b['Z'].isnull().all())
        with self.assertRaises(rv.ReplayError):
            rv.align_prices(o, o.copy(), ['A', 'Z'], {'Z'})
        with self.assertRaises(rv.ReplayError):
            rv.align_prices(o[['A']], o[['A']], ['A'], {'A'})        # 0050 required

    def test_model_hash_checked_before_load(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'model.json')
            with open(p, 'wb') as f:
                f.write(b'{}')
            with self.assertRaises(rv.ReplayError):
                rv.check_model_hash(p)

    def test_pins(self):
        self.assertEqual(rv.MODEL_SHA256, 'e6991996da02383ed3829b836b893c73fce8191be3720c4361c37157e4d78373')
        self.assertEqual(rv.ROUNDS, 166)
        self.assertEqual((len(rv.TO_CF), len(rv.FEATURES_49)), (89, 49))
        self.assertEqual(rv.FEATURES_49[:3], ['sma240', 'pe', 'acc240'])
        self.assertEqual(rv.FEATURES_49[-3:], ['mom2', 'mom3', 'rsv20'])

    def test_feature_names_exact_no_fallback(self):
        rv.check_feature_names(list(rv.FEATURES_49))
        with self.assertRaises(rv.ReplayError):
            rv.check_feature_names(None)
        with self.assertRaises(rv.ReplayError):
            rv.check_feature_names(list(rv.TO_CF))                  # 89 names
        with self.assertRaises(rv.ReplayError):
            rv.check_feature_names(rv.FEATURES_49[1:] + rv.FEATURES_49[:1])   # order matters

    def test_gate_89_then_model_49(self):
        j = np.arange(89) / 100.
        X = np.tile(j, (4, 1))
        X[1, rv.TO_CF.index('dy')] = np.nan            # in TO_CF, not a model feature: still dropped
        X[2, rv.TO_CF.index('pe')] = 1000.             # overflow NaN after tanh: row kept, value missing
        X[3, rv.TO_CF.index('rsv20')] = np.nan         # model feature NaN: dropped
        elig, Xm = rv.gate_and_model_matrix(X)
        self.assertEqual(elig.tolist(), [True, False, True, False])
        self.assertEqual(Xm.shape, (2, 49))
        self.assertEqual(Xm.dtype, np.float64)
        for k, n in enumerate(rv.FEATURES_49):
            if n != 'pe':
                self.assertEqual(Xm[0, k], rv.legacy_tanh(np.array([rv.TO_CF.index(n) / 100.]))[0])
        self.assertTrue(math.isnan(Xm[1, 1]) and rv.FEATURES_49[1] == 'pe')

    def test_version_tuple(self):
        self.assertEqual(rv.vtuple('1.6.0'), (1, 6))
        self.assertEqual(rv.vtuple('2.1.4'), (2, 1))

    def test_prices_dates_strict(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'prices.csv')
            with open(p, 'w') as f:
                f.write('stock_id,date,open,close\nA,2020-02-30,1,1\n')
            with self.assertRaises(rv.ReplayError):
                rv.load_prices(p, T('2020-01-01'))


class Inputs(unittest.TestCase):
    def test_grid(self):
        rv.check_grid([['2020-01-01', 'A'], ['2020-01-01', 'B']], ['2020-01-01'], ['A', 'B'])
        with self.assertRaises(rv.ReplayError):
            rv.check_grid([['2020-01-01', 'B'], ['2020-01-01', 'A']], ['2020-01-01'], ['A', 'B'])

    def test_gate_preserves_overflow_nan(self):
        y = rv.legacy_tanh(np.array([[0.0, 0.5, 1000.0]]))
        self.assertEqual(y[0, 0], 0.0)
        self.assertAlmostEqual(y[0, 1], math.tanh(0.5), places=15)
        self.assertTrue(math.isnan(y[0, 2]))

    def test_refuse_existing_out(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(rv.main([t, t]), 1)


class Backtest(unittest.TestCase):
    def test_costs_floor_resume_truncation(self):
        idx = pd.to_datetime(['2019-12-31', '2020-01-02', '2020-01-03', '2020-02-03', '2020-02-04'])
        op = pd.DataFrame({'A': [10., 9, 10, 12, 12], 'B': [20., 25, 20, 20, 20]}, index=idx)   # 01-02 open differs
        cl = pd.DataFrame({'A': [10., 10, 11, 13, 13], 'B': [20., 20, 22, 20, 20]}, index=idx)
        dates = [T('2020-01-02'), T('2020-02-01')]
        bt = rv.backtest(dates, [(['A', 'B'], [1.2, 1.0]), (['A'], [np.nan])], op, cl, quiet)
        buys = [x for x in bt['ledger'] if x['action'] == 'BUY']
        self.assertEqual([x['quantity_lots'] for x in buys[:2]], [24.882, 12.441])
        K, C = rv.SELL_KEEP, rv.BUY_COST
        m = 500000 - 10 * 1000 * C * 24.882                      # buy at 2020-01-03 open (signal 01-02 + 1 day)
        m -= 20 * 1000 * C * 12.441
        m = m + 11 * 24.882 * 1000. + 22 * 12.441 * 1000.        # sell at 2020-01-03 close
        q = float(int((m // 1 / (12 * 1000 * C)) * 1000.)) / 1000.
        m -= 12 * 1000 * C * q                                  # buy at 2020-02-03 open
        m += 12 * q * 1000.                                     # resume at last BUY open
        self.assertEqual(bt['money'], m)
        p0, p1 = bt['periods'][:2]
        self.assertEqual((p0['signal_date'], p0['buy_date']), ('2020-01-02', '2020-01-03'))   # not the signal day
        self.assertEqual((p1['signal_date'], p1['sell_date'], p1['buy_date']),
                         ('2020-02-01', '2020-01-03', '2020-02-03'))
        self.assertEqual(p1['mycount'], np.array([1.1, 1.1]).mean() * K)
        self.assertEqual(bt['rs'][0], np.array([1.2, 1.0]).mean() * K)
        self.assertTrue(math.isnan(bt['rs'][1]))
        self.assertEqual(len(bt['myrs']), 3)
        self.assertEqual(bt['final_mycount'], 1.0 * K)

    def test_friday_signal_then_trading_day_signal(self):
        idx = pd.to_datetime(['2020-01-02', '2020-01-03', '2020-01-06', '2020-01-07'])   # Thu Fri Mon Tue
        op = pd.DataFrame({'A': [10., 11, 12, 13]}, index=idx)
        cl = pd.DataFrame({'A': [10., 11, 14, 15]}, index=idx)
        bt = rv.backtest([T('2020-01-03'), T('2020-01-06')], [(['A'], [1.0]), (['A'], [1.0])], op, cl, quiet)
        p0, p1 = bt['periods'][:2]
        self.assertEqual((p0['signal_date'], p0['buy_date']), ('2020-01-03', '2020-01-06'))   # Fri -> Mon
        self.assertEqual((p1['signal_date'], p1['sell_date'], p1['buy_date']),
                         ('2020-01-06', '2020-01-06', '2020-01-07'))                           # sell on signal day
        sell = [x for x in bt['ledger'] if x['action'] == 'SELL'][0]
        self.assertEqual((sell['date'], sell['price']), ('2020-01-06', 14.))
        self.assertFalse(p0['buy_clamped'] or p1['buy_clamped'])

    def test_last_signal_clamped(self):
        idx = pd.to_datetime(['2020-01-02', '2020-01-03'])
        op = pd.DataFrame({'A': [10., 11]}, index=idx)
        bt = rv.backtest([T('2020-01-03')], [(['A'], [np.nan])], op, op.copy(), quiet)
        self.assertEqual(bt['periods'][0]['buy_date'], '2020-01-03')
        self.assertTrue(bt['periods'][0]['buy_clamped'])

    def test_benchmark_division_and_truncation(self):
        c = pd.Series([400., 400., 100.], index=pd.to_datetime(['2025-06-16', '2025-06-17', '2025-06-18']))
        cv = rv.curves([T('2025-06-16'), T('2025-06-18')], [1.1, 0.9], [1.0, 1.05, 0.99], c, T('2025-06-18'))
        self.assertEqual(cv['0050 return'].tolist(), [1.0, 1.0, 1.0])   # 2025-06-17 inclusive
        self.assertEqual(cv['Theoretically'].tolist(), [1.0, 1.0, 1.1])
        self.assertEqual(cv['Actual'].tolist(), [1.0, 1.0, 1.05])       # terminal 0.99 dropped


if __name__ == '__main__':
    unittest.main()
