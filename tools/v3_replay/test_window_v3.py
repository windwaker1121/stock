"""Synthetic tests for window_v3 (no real files; TA-Lib and XGBoost replaced by stand-ins)."""
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import replay_v3 as rv
import window_v3 as wv

ff = wv.ff
quiet = lambda *a, **k: None
sha = lambda b: hashlib.sha256(b).hexdigest()
STOCKS = ['0050', 'A', 'B', 'C']
DAYS = pd.bdate_range('2017-06-01', '2020-03-31')
WIN = dict(warmup_start='2017-07-03', backtest_start='2019-08-01', backtest_end='2019-12-31')
WS, BE = pd.Timestamp(WIN['warmup_start']), pd.Timestamp(WIN['backtest_end'])
SIGNALS = ['2019-08-10', '2019-09-10', '2019-10-10', '2019-11-10', '2019-12-10']
COLS, MODEL = json.dumps(rv.TO_CF).encode(), b'{"synthetic": "gc89"}'
OUTPUTS = {'scores.csv', 'coverage.csv', 'ledger.csv', 'periods.csv', 'curves.csv', 'summary.json',
           'features.f64.bin', 'feature_names.json', 'feature_keys.json', 'context.json', 'run.json'}


def catalog():
    out = []
    for i, n in enumerate(rv.TO_CF):
        m = re.fullmatch(r'(acc|bias|rsv|sma|mom)([0-9]*)', n)
        if n in ('pe', 'pn', 'dy'):
            out.append(dict(name=n, family='valuation', talib=None))
        elif m and m.group(1) == 'sma':
            out.append(dict(name=n, family='sma', talib=dict(function='SMA', outputs=['real'],
                                                             parameters={'timeperiod': int(m.group(2))}, lookback=0)))
        elif m:
            out.append(dict(name=n, family=m.group(1), talib=None))
        else:
            out.append(dict(name=n, family='talib', talib=dict(function='T%d' % i, outputs=['real'],
                                                               parameters={}, lookback=0)))
    return out


def factory(function, params):          # causal TA-Lib stand-in
    if function == 'SMA':
        n = params['timeperiod']
        return ['real'], lambda x: x['close'].rolling(n).mean().to_numpy()
    j = int(function[1:])
    return ['real'], lambda x: np.tanh(x['close'].to_numpy() / 50. - 1 + j / 89.)


def fake_predict(model_path, X, spec=None):
    assert spec is rv.GC89 and X.shape[1] == 89
    rv.check_model_hash(model_path, spec.sha256)
    return np.nansum(X * np.linspace(1., 2., 89), axis=1), 'fake'


def write_input(d, days=DAYS, tamper=lambda t: 1., drop_rev=(), zero_rev=(), **ctx_over):
    rows = []
    for k, s in enumerate(STOCKS):
        for t in days[::-1]:                             # stock ascending, date descending (source order)
            x = t.toordinal() - 736000
            c = (50. + 10 * k + 5 * math.sin(x / 7. + k) + 0.01 * x) * tamper(t)
            rows.append([s, t.strftime('%Y-%m-%d'), c - .3, c, c + 1, c - 1, 1e6 + k, 10. + k, 1.5, 3.])
    months = pd.date_range(days[0].replace(day=1), days[-1], freq='MS') + pd.Timedelta(days=9)
    rrows = [[s, t.strftime('%Y-%m-%d'),
              0. if t.strftime('%Y-%m-%d') in zero_rev else (1000. + 100 * k + 50 * math.sin(t.month + k)) * tamper(t)]
             for k, s in enumerate(STOCKS) if k for t in months[::-1] if t.strftime('%Y-%m-%d') not in drop_rev]
    files = {'prices.csv': pd.DataFrame(rows, columns=ff.PRICE_COLUMNS).to_csv(index=False).encode(),
             'revenues.csv': pd.DataFrame(rrows, columns=ff.REVENUE_COLUMNS).to_csv(index=False).encode(),
             'catalog.json': json.dumps({'features': catalog()}).encode(), 'columns.json': COLS, 'model.json': MODEL}
    ctx = dict(schema=ff.CONTEXT_SCHEMA, start_date='2010-01-01', mode='ascending', source_universe=STOCKS,
               selected_stocks=STOCKS[1:], sample_dates=SIGNALS[1:],          # source omits the first period
               revenue_shift=False, month_offset_days=0,
               claims=dict(point_in_time_verified=False, cache_provenance_verified=False))
    ctx.update(ctx_over)
    files['context.json'] = json.dumps(ctx).encode()
    files['manifest.json'] = json.dumps({'files': {n: {'sha256': sha(files[n + '.csv'])}
                                                   for n in ('prices', 'revenues')}}).encode()
    os.makedirs(d)
    for n, b in files.items():
        with open(os.path.join(d, n), 'wb') as f:
            f.write(b)
    return d


class Window(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.t = t.name
        self.src = write_input(os.path.join(self.t, 'in'))
        self.enterContext(mock.patch.object(rv, 'GC89_COLUMNS_SHA256', sha(COLS)))
        self.enterContext(mock.patch.object(rv, 'GC89', rv.GC89._replace(sha256=sha(MODEL))))
        self.enterContext(mock.patch.object(rv, 'predict', fake_predict))

    def go(self, name='out', src=None, **kw):
        out = os.path.join(self.t, name)
        wv.run(src or self.src, out, log=quiet, indicator_factory=factory, **dict(WIN, **kw))
        return out

    def rejects(self, pattern, src=None, **kw):
        before = sorted(os.listdir(self.t))
        with self.assertRaisesRegex(rv.ReplayError, pattern):
            self.go(src=src, **kw)
        self.assertEqual(sorted(os.listdir(self.t)), before)            # no OUT, no staging left

    def variant(self, name, **kw):
        return write_input(os.path.join(self.t, name), **kw)

    def read(self, out, name):
        return pd.read_csv(os.path.join(out, name), dtype=str)

    def test_fixed_window_outputs(self):
        out = self.go(as_of='2020-01-05')
        self.assertEqual(set(os.listdir(out)), OUTPUTS)
        per, led = self.read(out, 'periods.csv'), self.read(out, 'ledger.csv')
        self.assertEqual(per['signal_date'].dropna().tolist(), SIGNALS)            # first period kept
        self.assertEqual((led['action'].iloc[0], led['date'].iloc[0]), ('BUY', '2019-08-12'))   # fresh money
        self.assertTrue(led['date'].between(WIN['backtest_start'], WIN['backtest_end']).all())
        self.assertTrue((self.read(out, 'coverage.csv')['n_eligible'].astype(int) > 0).all())
        cv = self.read(out, 'curves.csv')
        self.assertEqual((cv['date'].iloc[0], cv['date'].iloc[-1]), ('2019-08-12', '2019-12-31'))
        with open(os.path.join(out, 'summary.json')) as f:
            s = json.load(f)
        self.assertEqual((s['counts']['loop_dates'], s['counts']['clamped_buys']), (5, 0))
        with open(os.path.join(out, 'context.json')) as f:
            c = json.load(f)
        self.assertEqual((c['start_date'], c['sample_dates']), (WIN['warmup_start'], SIGNALS))
        with open(os.path.join(out, 'run.json')) as f:
            r = json.load(f)
        self.assertGreaterEqual(r['warmup']['trading_days_through_first_signal'], wv.WARMUP_DAYS)
        self.assertEqual((r['as_of'], r['model']['rounds'], r['model']['features']), ('2020-01-05', 87, 89))
        self.assertEqual(os.path.getsize(os.path.join(out, 'features.f64.bin')), 5 * 3 * 89 * 8)

    def test_independent_of_as_of_and_outside_data(self):
        a = self.go('a', as_of='2019-12-31')
        src = self.variant('in2', days=pd.bdate_range('2017-01-02', '2020-06-30'),
                           tamper=lambda t: 1.7 if t < WS or t > BE else 1.)
        b = self.go('b', src=src, as_of='2026-12-22')
        for n in sorted(OUTPUTS - {'run.json'}):
            with open(os.path.join(a, n), 'rb') as fa, open(os.path.join(b, n), 'rb') as fb:
                self.assertEqual(fa.read(), fb.read(), n)
        runs = []
        for d in (a, b):
            with open(os.path.join(d, 'run.json')) as f:
                r = json.load(f)
            runs.append({k: v for k, v in r.items() if k not in ('as_of', 'inputs_sha256')})
        self.assertEqual(runs[0], runs[1])

    def test_dates(self):
        for kw in (dict(warmup_start='2017-7-03'), dict(backtest_end='2019-02-30'),
                   dict(warmup_start=WIN['backtest_start']), dict(backtest_start='2020-01-02'),
                   dict(as_of='2019-12-30'), dict(backtest_start='2019-12-11')):
            with self.subTest(**kw):
                self.rejects('', **kw)
        self.assertEqual(wv.tenths(dt.date(2019, 8, 10), dt.date(2019, 10, 9)),
                         [dt.date(2019, 8, 10), dt.date(2019, 9, 10)])
        self.assertEqual(wv.tenths(dt.date(2019, 12, 10), dt.date(2020, 1, 10)),
                         [dt.date(2019, 12, 10), dt.date(2020, 1, 10)])

    def test_first_period_warmup_insufficient(self):
        self.rejects('warmup too short', warmup_start='2018-01-02')

    def test_warmup_uses_market_union_calendar(self):
        src = self.variant('gap')
        p = os.path.join(src, 'prices.csv')
        df = pd.read_csv(p, dtype=str)
        gap = (df['stock_id'] == '0050') & (df['date'] >= '2017-07-03') & (df['date'] <= '2017-12-31')
        self.assertGreater(gap.sum(), 100)
        with open(p, 'wb') as f:                                    # 0050 loses early rows; others keep them
            f.write(df[~gap].to_csv(index=False).encode())
        mp = os.path.join(src, 'manifest.json')
        with open(p, 'rb') as f, open(mp, 'w') as g:
            json.dump({'files': {'prices': {'sha256': sha(f.read())},
                                 'revenues': {'sha256': wv.sha256(os.path.join(src, 'revenues.csv'))}}}, g)
        first = pd.Timestamp(SIGNALS[0])
        self.assertLess(len(DAYS[(DAYS >= '2018-01-01') & (DAYS <= first)]), wv.WARMUP_DAYS)
        out = self.go(src=src)
        with open(os.path.join(out, 'run.json')) as f:
            r = json.load(f)
        union = len(DAYS[(DAYS >= WS) & (DAYS <= first)])
        self.assertEqual((r['warmup']['calendar'], r['warmup']['trading_days_through_first_signal']),
                         ('market_union', union))
        self.assertGreaterEqual(union, wv.WARMUP_DAYS)
        self.assertLess(union - int(gap.sum()), wv.WARMUP_DAYS)       # 0050-only count would have failed

    def test_warmup_start_before_snapshot_rejected(self):
        self.rejects('does not cover', warmup_start='2017-05-01')     # snapshot starts 2017-06-01

    def test_end_back_pressure_rejected(self):
        self.rejects('no later opening', backtest_end='2019-12-10')              # last signal == last trading day
        self.rejects('0050 trading day', backtest_end='2019-12-28')              # Saturday
        src = self.variant('short', days=pd.bdate_range('2017-06-01', '2019-12-20'))
        self.rejects('0050 trading day', src=src)                                # data ends early: no truncation

    def test_revenue_marks_and_empty_period(self):
        self.rejects('no revenue mark', src=self.variant('r1', drop_rev={'2019-09-10'}))
        src = self.variant('r2', zero_rev={'2019-09-10', '2019-10-10'})         # 0/0 -> mom NaN for all stocks
        self.rejects(r"without eligible rows \['2019-11-10', '2019-12-10'\]", src=src)

    def test_integrity_guards(self):
        cases = [('prices.csv', lambda b: b + b'\n', 'manifest'), ('model.json', lambda b: b + b' ', 'model.json'),
                 ('columns.json', lambda b: json.dumps(rv.TO_CF[::-1]).encode(), 'columns.json')]
        for i, (n, edit, pattern) in enumerate(cases):
            src = self.variant('g%d' % i)
            p = os.path.join(src, n)
            with open(p, 'rb') as f:
                b = f.read()
            with open(p, 'wb') as f:
                f.write(edit(b))
            self.rejects(pattern, src=src)
        self.rejects('revenue_shift', src=self.variant('g9', revenue_shift=True))
        out = os.path.join(self.t, 'out')
        os.mkdir(out)
        self.rejects('OUT exists')
        args = [self.src, out] + sum([['--' + k.replace('_', '-'), v] for k, v in WIN.items()], [])
        self.assertEqual(wv.main(args), 1)


class FakeBooster:
    names, nfeat, rounds = None, 89, 87

    def __init__(self, params):
        self.feature_names = FakeBooster.names

    def load_model(self, p):
        pass

    def set_param(self, p):
        pass

    def save_config(self):
        return json.dumps({'learner': {'objective': {'name': 'reg:squarederror'}}})

    def get_dump(self):
        return ['tree'] * FakeBooster.rounds

    def num_features(self):
        return FakeBooster.nfeat

    def predict(self, d):
        assert d.names == list(self.feature_names)
        return np.zeros(d.n, np.float32)


class FakeDMatrix:
    def __init__(self, X, missing=None, feature_names=None, nthread=None):
        self.n, self.names = len(X), feature_names


class ModelGuard(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = os.path.join(t.name, 'model.json')
        with open(self.path, 'wb') as f:
            f.write(MODEL)
        self.enterContext(mock.patch.dict(sys.modules, {'xgboost': types.SimpleNamespace(
            __version__='2.1.4', Booster=FakeBooster, DMatrix=FakeDMatrix)}))
        self.gc = rv.GC89._replace(sha256=sha(MODEL))
        self.leg = rv.legacy_spec()._replace(sha256=sha(MODEL))

    def predict(self, spec, names, nfeat=None, rounds=None):
        FakeBooster.names, FakeBooster.nfeat = names, nfeat or len(spec.features)
        FakeBooster.rounds = rounds or spec.rounds
        return rv.predict(self.path, np.zeros((2, len(spec.features))), spec)

    def test_pins(self):
        self.assertEqual(rv.GC89.sha256, 'a8ff94c4e06784ade5e891ced1aaca2c2bc813da1102d07b84af9667e2b46a4c')
        self.assertEqual(rv.GC89_COLUMNS_SHA256, 'dff252ec369e6c6752cf909ede0f712fb1a4479431c5dd026188f5761a85a1a1')
        self.assertEqual((rv.GC89.rounds, rv.GC89.features), (87, tuple(rv.TO_CF)))
        self.assertEqual(rv.UNNAMED_ORDER, {rv.GC89_SHA256: tuple(rv.TO_CF)})
        self.assertEqual(rv.legacy_spec()[:3], (rv.MODEL_SHA256, 166, tuple(rv.FEATURES_49)))

    def test_named_must_match_exactly(self):
        self.assertEqual(len(self.predict(self.gc, list(rv.TO_CF))[0]), 2)
        for names in (rv.TO_CF[::-1], rv.FEATURES_49):
            with self.assertRaises(rv.ReplayError):
                self.predict(self.gc, list(names))

    def test_unnamed_only_for_pinned_hash(self):
        with self.assertRaisesRegex(rv.ReplayError, 'no feature names'):
            self.predict(self.gc, None)                   # hash not in UNNAMED_ORDER
        with mock.patch.dict(rv.UNNAMED_ORDER, {sha(MODEL): tuple(rv.TO_CF)}):
            self.assertEqual(len(self.predict(self.gc, None)[0]), 2)
            with self.assertRaises(rv.ReplayError):
                self.predict(self.gc, None, nfeat=88)
            with self.assertRaisesRegex(rv.ReplayError, 'no feature names'):
                self.predict(self.leg, None)              # never fill names for the 49 model
        self.assertEqual(len(self.predict(self.leg, list(rv.FEATURES_49))[0]), 2)

    def test_hash_rounds_and_default(self):
        with self.assertRaisesRegex(rv.ReplayError, 'sha256'):
            self.predict(rv.GC89, list(rv.TO_CF))         # real pin != synthetic file
        with self.assertRaisesRegex(rv.ReplayError, 'rounds'):
            self.predict(self.gc, list(rv.TO_CF), rounds=86)
        with self.assertRaisesRegex(rv.ReplayError, 'sha256'):
            rv.predict(self.path, np.zeros((2, 49)))       # default stays legacy 49 pin
        X = np.arange(89 * 2, dtype=np.float64).reshape(2, 89) / 200.
        elig, Xm = rv.gate_and_model_matrix(X, rv.GC89)
        self.assertTrue(elig.all())
        self.assertTrue(np.array_equal(Xm, rv.legacy_tanh(X)))
        self.assertEqual(rv.gate_and_model_matrix(X)[1].shape, (2, 49))


if __name__ == '__main__':
    unittest.main()
