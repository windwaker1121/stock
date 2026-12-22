#!/usr/bin/env python3
"""rich_tanh_v3.py -d 10 --test (PRIMARY) offline replay: candidate snapshot, local reconstruction only.

Usage: replay_v3.py DIR OUT   (OUT must not exist)
"""
import collections
import datetime as dt
import hashlib
import json
import math
import os
import sys

import numpy as np
import pandas as pd

TO_CF = [
    'sma240', 'pe', 'acc240', 'acc60', 'acc120', 'rsv240', 'acc20', 'pn', 'HT_DCPERIOD', 'acc5',
    'BETA', 'ADOSC', 'CMO', 'SIN', 'mom8', 'mom10', 'acc10', 'ULTOSC', 'bias5', 'STDDEV',
    'MACDEXTmacdsignal', 'mom6', 'dy', 'mom2', 'mom4', 'mom1', 'BOP', 'PLUS_DI', 'bias240', 'rsv120',
    'MFI', 'mom9', 'SUB', 'ATR', 'MINUS_DI', 'ADXR', 'mom7', 'bias120', 'MINUS_DM', 'ADX',
    'TRANGE', 'PPO', 'DX', 'mom5', 'CCI', 'mom3', 'STOCHslowd', 'LINEARREG_ANGLE', 'bias10', 'bias60',
    'HT_SINEsine', 'HT_SINEleadsine', 'rsv60', 'STOCHRSIfastd', 'bias20', 'RSI', 'MOM', 'STOCHFfastk',
    'MACDEXTmacdhist', 'HT_DCPHASE', 'sma120', 'LINEARREG_SLOPE', 'WILLR', 'sma60', 'rsv20', 'AROONOSC',
    'MACDFIXmacdsignal', 'MACDmacdsignal', 'sma5', 'sma30', 'APO', 'MACDFIXmacdhist', 'STOCHFfastd',
    'AROONaroonup', 'AROONaroondown', 'rsv10', 'MACDmacd', 'MACDFIXmacd', 'sma10', 'ROCP', 'MACDEXTmacd',
    'MACDmacdhist', 'sma20', 'ROCR', 'STOCHslowk', 'ROC', 'STOCHRSIfastk', 'rsv', 'HT_TRENDMODE',
]
assert len(TO_CF) == 89
# ordered model inputs (all inside TO_CF); the 89-name gate/dropna is applied first
FEATURES_49 = [
    'sma240', 'pe', 'acc240', 'acc60', 'acc120', 'rsv240', 'acc20', 'pn', 'HT_DCPERIOD', 'acc5',
    'BETA', 'ADOSC', 'CMO', 'SIN', 'mom8', 'mom10', 'acc10', 'ULTOSC', 'bias5', 'STDDEV',
    'MACDEXTmacdsignal', 'MACDFIXmacdsignal', 'MACDmacdsignal', 'bias60', 'MACDEXTmacdhist',
    'MACDFIXmacdhist', 'MACDmacdhist', 'bias120', 'rsv60', 'TRANGE', 'rsv120', 'ROCP', 'CCI',
    'mom7', 'mom9', 'mom4', 'MOM', 'mom6', 'ROCR', 'ROC', 'WILLR', 'bias20', 'mom5', 'mom1',
    'bias10', 'ATR', 'mom2', 'mom3', 'rsv20',
]
assert len(FEATURES_49) == 49 and len(set(FEATURES_49)) == 49 and set(FEATURES_49) <= set(TO_CF)
MODEL_IDX = [TO_CF.index(n) for n in FEATURES_49]
SELL_KEEP = 1 - 3 / 1000 - 1.425 / 1000 * 2 * 0.6   # legacy expression, same float
BUY_COST = 1 + 3 / 1000 + 1.425 / 1000 * 2 * 0.6
ROUNDS = 166
MODEL_SHA256 = 'e6991996da02383ed3829b836b893c73fce8191be3720c4361c37157e4d78373'  # Reg_fil_1_1_xgbs.pickle[0]
LOOP_FROM = pd.Timestamp('2016-01-01')
CUT_0050 = pd.Timestamp('2025-06-17')
DAY = pd.Timedelta('1d')

# Explicit model configurations (passed to run/predict; no monkeypatching). spec=None -> legacy 49 globals above.
ModelSpec = collections.namedtuple('ModelSpec', 'sha256 rounds features gate_note model_note')
LEGACY_GATE_NOTE = ('rows with NaN in any of 89 to_cf dropped; legacy float64 exp ratio, overflow NaN kept as missing; '
                    'then the ordered 49 model features (subset of to_cf) feed the DMatrix')
LEGACY_MODEL_NOTE = ('model.json = Reg_fil_1_1_xgbs.pickle[0] (reg:squarederror, 166 trees), sha256-checked before load, '
                     'feature names/order verified exactly (no unnamed fallback), Booster/DMatrix missing=nan, nthread=1, '
                     'CPU predictor (xgboost 1.6.0 cpu_predictor / 2.1.4 device=cpu), rank model disabled, no retraining')
GC89_SHA256 = 'a8ff94c4e06784ade5e891ced1aaca2c2bc813da1102d07b84af9667e2b46a4c'          # raw XGBoost 1.2 JSON
GC89_COLUMNS_SHA256 = 'dff252ec369e6c6752cf909ede0f712fb1a4479431c5dd026188f5761a85a1a1'  # columns.json bytes
GC89 = ModelSpec(
    GC89_SHA256, 87, tuple(TO_CF),
    'rows with NaN in any of 89 to_cf dropped; legacy float64 exp ratio, overflow NaN kept as missing; '
    'then all 89 to_cf in original order feed the DMatrix',
    'model.json = GC 89-feature XGBoost JSON (reg:squarederror, 87 trees), raw sha256 checked before load, file never '
    'rewritten; names must equal to_cf order exactly, or for this exact unnamed hash are set in memory from the checked '
    'to_cf order; Booster/DMatrix missing=nan, nthread=1, CPU predictor (xgboost 1.6.0 cpu_predictor / 2.1.4 '
    'device=cpu), rank model disabled, no retraining')
# Unnamed model JSON is accepted ONLY for these exact raw hashes, with the order verified against the source Booster.
UNNAMED_ORDER = {GC89_SHA256: tuple(TO_CF)}


def legacy_spec():
    return ModelSpec(MODEL_SHA256, ROUNDS, tuple(FEATURES_49), LEGACY_GATE_NOTE, LEGACY_MODEL_NOTE)


class ReplayError(Exception):
    pass


def need(cond, msg):
    if not cond:
        raise ReplayError(msg)


def iso(t):
    return t.strftime('%Y-%m-%d')


def fnum(x):
    return float(x) if x is not None and math.isfinite(float(x)) else None


def load_json(d, name):
    with open(os.path.join(d, name), encoding='utf-8') as f:
        return json.load(f)


def parse_dates(xs, what):
    need(isinstance(xs, list) and xs and all(isinstance(x, str) for x in xs), f'{what}: need non-empty list of ISO strings')
    try:
        ts = [pd.Timestamp(dt.date.fromisoformat(x)) for x in xs]
    except ValueError as e:
        raise ReplayError(f'{what}: impossible date ({e})')
    need(all(a < b for a, b in zip(ts, ts[1:])), f'{what}: not strictly ascending')
    return pd.DatetimeIndex(ts)


def load_context(d):
    c = load_json(d, 'context.json')
    need(isinstance(c, dict), 'context.json must be an object')
    need(c.get('revenue_shift') is False, 'context: revenue_shift must be false')
    need(type(c.get('month_offset_days')) is int and c['month_offset_days'] == 0, 'context: month_offset_days must be 0')
    start = parse_dates([c.get('start_date')], 'start_date')[0]
    stocks = c.get('selected_stocks')
    need(isinstance(stocks, list) and stocks and all(isinstance(s, str) and s for s in stocks)
         and len(set(stocks)) == len(stocks), 'context: bad selected_stocks')
    return start, parse_dates(c.get('sample_dates'), 'sample_dates'), stocks, c['sample_dates']


def check_grid(keys, sample_strs, stocks):
    need(keys == [[d, s] for d in sample_strs for s in stocks],
         'feature_keys != date-major sample_dates x selected_stocks grid')


def load_features(d, n_rows):
    names, cols = load_json(d, 'feature_names.json'), load_json(d, 'columns.json')
    need(cols == TO_CF, 'columns.json differs from legacy 89 to_cf names/order')
    need(isinstance(names, list) and all(isinstance(n, str) for n in names) and len(set(names)) == len(names)
         and set(TO_CF) <= set(names), 'feature_names.json: duplicate/non-string or missing to_cf names')
    p = os.path.join(d, 'features.f64.bin')
    need(os.path.getsize(p) == n_rows * len(names) * 8, 'features.f64.bin size != keys x names x 8')
    X = np.fromfile(p, dtype='<f8').reshape(n_rows, len(names))
    return np.ascontiguousarray(X[:, [names.index(c) for c in TO_CF]], dtype=np.float64)


def legacy_tanh(X):
    """Original exp ratio; overflow -> inf/inf -> NaN is preserved."""
    with np.errstate(over='ignore', invalid='ignore'):
        return (np.exp(X) - np.exp(-X)) / (np.exp(X) + np.exp(-X))


def vtuple(v):
    out = []
    for p in str(v).split('.')[:2]:
        digits = ''.join(ch for ch in p if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def check_model_hash(model_path, sha256=None):
    want = MODEL_SHA256 if sha256 is None else sha256
    with open(str(model_path), 'rb') as f:
        got = hashlib.sha256(f.read()).hexdigest()
    need(got == want, f'model.json sha256 {got} != {want}')


def gate_and_model_matrix(X89, spec=None):
    """89-name gate/dropna first, original exp-ratio float64 on the kept rows, THEN the ordered model columns
    (legacy 49 by default). Overflow NaN in a model column stays missing (row is kept)."""
    idx = MODEL_IDX if spec is None else [TO_CF.index(n) for n in spec.features]
    elig = ~np.isnan(X89).any(axis=1)
    return elig, np.ascontiguousarray(legacy_tanh(X89[elig])[:, idx], dtype=np.float64)


def check_feature_names(names, features=None):
    feats = FEATURES_49 if features is None else list(features)
    need(names is not None, 'model has no feature names (no unnamed fallback)')
    need(list(names) == list(feats), f'model feature names/order != {len(feats)} ordered features')


def predict(model_path, X, spec=None):
    """X: float64 (n, k) in spec.features order (default: legacy FEATURES_49)."""
    import xgboost as xgb
    spec = legacy_spec() if spec is None else spec
    feats = list(spec.features)
    check_model_hash(model_path, spec.sha256)          # before any load
    need(X.ndim == 2 and X.shape[1] == len(feats), f'model matrix must have {len(feats)} columns')
    ver = xgb.__version__
    bst = xgb.Booster({'nthread': 1})
    bst.load_model(str(model_path))
    if vtuple(ver) < (2, 0):                           # 1.6.0: CPU predictor
        bst.set_param({'nthread': 1, 'predictor': 'cpu_predictor'})
    else:                                              # 2.1.4: device cpu
        bst.set_param({'nthread': 1, 'device': 'cpu'})
    obj = json.loads(bst.save_config())['learner']['objective']['name']
    need(obj == 'reg:squarederror', f'model objective {obj} != reg:squarederror')
    rounds = len(bst.get_dump())
    need(rounds == spec.rounds, f'model rounds {rounds} != {spec.rounds}')
    if bst.feature_names is None and UNNAMED_ORDER.get(spec.sha256) == tuple(feats):
        need(bst.num_features() == len(feats), f'unnamed model has {bst.num_features()} features != {len(feats)}')
        bst.feature_names = feats                      # in memory only; the file is never rewritten
    check_feature_names(bst.feature_names, feats)
    return bst.predict(xgb.DMatrix(X, missing=np.nan, feature_names=feats, nthread=1)), ver


def load_prices(path, start):
    df = pd.read_csv(str(path), usecols=['stock_id', 'date', 'open', 'close'], na_values=['\\N'],
                     dtype={'stock_id': str, 'date': str, 'open': 'float64', 'close': 'float64'},
                     float_precision='round_trip')
    need(not df[['stock_id', 'date']].isna().any().any(), 'prices.csv: null stock_id/date')
    try:
        for s in df['date'].unique():
            dt.date.fromisoformat(s)                     # strict YYYY-MM-DD (py3.7+)
        df['date'] = pd.to_datetime(df['date'], format='%Y-%m-%d')
    except ValueError as e:
        raise ReplayError(f'prices.csv: impossible date ({e})')
    df = df[df['date'] >= start]
    need(len(df), 'prices.csv: no rows >= start_date')
    need(not df.duplicated(['stock_id', 'date']).any(), 'prices.csv: duplicate (stock_id, date)')
    piv = lambda v: df.pivot(index='date', columns='stock_id', values=v).sort_index().ffill()
    return piv('open'), piv('close')


def align_prices(open_ff, close_ff, stocks, ever_eligible):
    """Universe stocks without price rows become all-NaN columns; 0050 is required.
    A missing stock that is ever eligible is rejected."""
    need('0050' in open_ff.columns and '0050' in close_ff.columns, 'no price marks for 0050')
    missing = [s for s in stocks if s not in open_ff.columns]
    bad = [s for s in missing if s in ever_eligible]
    need(not bad, f'no price marks for eligible stocks {bad[:10]}')
    cols = list(stocks) + ([] if '0050' in stocks else ['0050'])
    return open_ff.reindex(columns=cols), close_ff.reindex(columns=cols), missing


def labels(open_sel, sample_dates):
    """Legacy add_profit_prediction_notadj: shift(-1) over all trading dates, THEN bfill reindex.
    Missing labels are never filled."""
    tom = open_sel.shift(-1).reindex(sample_dates, method='bfill')
    return (tom.shift(-1) / tom).to_numpy()


def label_nan_allowed(open_sel, sample_dates):
    """True where a NaN label is legitimate: the next sample has no next opening mark
    (e.g. last signal beyond the last trading day) or there is no next sample."""
    tom = open_sel.shift(-1).reindex(sample_dates, method='bfill')
    return tom.shift(-1).isnull().to_numpy()


def select_top2(scores):
    s = np.asarray(scores)
    need(len(s) >= 2, 'single eligible row on a loop date: legacy .loc returns a Series and fails')
    return s >= np.sort(s)[-2]                  # == nlargest(2).iloc[-1]; ties kept


def trade_anchor(sig):
    """Signal date + one calendar day: sell = last trading day <= signal, buy = first trading day > signal."""
    return sig + DAY


def sell_date(d, idx):
    s = d - DAY
    need(s >= idx[0], f'no trading date on or before {iso(s)} (legacy loops forever)')
    while s not in idx:
        s -= DAY
    return s


def buy_date(d, idx):
    while d not in idx:
        if d >= idx[-1]:
            return idx[-1], True
        d += DAY
    return d, False


def backtest(dates, picks, ori_open, ori_close, log=print):
    idx = ori_open.index
    money, pool, rs, myrs, ledger, periods, d = 500000, {}, [], [], [], [], None
    for k, (sig, (ids, rets)) in enumerate(zip(dates, picks)):
        log('condition', ids)
        r = np.array(rets, dtype=np.float64).mean() if len(rets) else np.nan
        rs.append(r * SELL_KEEP)
        mycount = 1.0
        anchor = trade_anchor(sig)               # signal date itself, labels and curves are not shifted
        sell_d = sell_date(anchor, idx)
        d, clamped = buy_date(anchor, idx)
        if clamped:
            log(sig, np.array(ids), 'xgb', '-> clamped to', d)
        rec = dict(period=k, signal_date=iso(sig), sell_date='', buy_date=iso(d), buy_clamped=clamped,
                   selections=' '.join(ids), n_selected=len(ids), r=r)
        if pool:
            log('sell at:', sell_d)
            row, tmp, rl = ori_close.loc[sell_d], money, []
            for sid, (op, q) in pool.items():
                c = row[sid]
                need(np.isfinite(c), f'missing close mark {sid} {iso(sell_d)}')
                rl.append(c / op)
                tmp += c * q * 1000.
                ledger.append(dict(period=k, action='SELL', date=iso(sell_d), stock_id=sid, price=c,
                                   quantity_lots=q, cash_flow=c * q * 1000., cash_after=tmp))
            mycount = np.array(rl).mean() * SELL_KEEP
            money, pool = tmp, {}
            rec['sell_date'] = iso(sell_d)
        log('已實現損益:', mycount, ('+' if mycount > 1 else '') + str((mycount - 1) * 100)[:6] + ' %')
        log('momth:', sig.month, '=' * 30)
        log(d, '-', money, '下月預計報酬:', r)
        rec.update(mycount=mycount, money_after_sell=money)
        log('buy at:', d)
        if not ids:                       # legacy: myrs.append(1); continue
            myrs.append(1)
            periods.append(dict(rec, money_after_buy=money))
            continue
        every, row = money // len(ids), ori_open.loc[d]
        for sid in ids:
            o = row[sid]
            need(np.isfinite(o) and o > 0, f'missing open mark {sid} {iso(d)}')
            price = o * 1000 * BUY_COST
            q = float(int((every / price) * 1000.)) / 1000.
            log(sid)
            pool[sid] = [o, q]
            money -= price * q
            ledger.append(dict(period=k, action='BUY', date=iso(d), stock_id=sid, price=o,
                               quantity_lots=q, cash_flow=-(price * q), cash_after=money))
        myrs.append(mycount)
        periods.append(dict(rec, money_after_buy=money))
    log(picks[-1][0] if picks else [])
    log(d)
    rl, row = [], (ori_open.loc[d] if pool else None)
    for sid, (op, q) in pool.items():        # legacy resume: mark at last BUY open, no fee
        o = row[sid]
        rl.append(o / op)
        money += o * q * 1000.
        ledger.append(dict(period='final', action='FINAL_MARK', date=iso(d), stock_id=sid, price=o,
                           quantity_lots=q, cash_flow=o * q * 1000., cash_after=money))
    fin = (np.array(rl).mean() if rl else np.nan) * SELL_KEEP
    myrs.append(fin)
    periods.append(dict(period='final', sell_date=iso(d) if rl else '', mycount=fin,
                        money_after_sell=money, money_after_buy=money))
    log('resume', money)
    return dict(money=money, rs=rs, myrs=myrs, ledger=ledger, periods=periods, last_buy=d, final_mycount=fin)


def curves(dates, rs, myrs, close0050, last):
    n, idx = len(dates), pd.DatetimeIndex(dates)
    th = pd.Series(([1.0] + list(rs))[:n], index=idx).loc[idx[0]:last].cumprod()
    ac = pd.Series(list(myrs)[:n], index=idx).loc[idx[0]:last].cumprod()   # terminal truncation
    s = close0050.loc[idx[0]:last].astype(np.float64).copy()
    s.loc[:CUT_0050] /= 4
    need(len(s) and np.isfinite(s.iloc[0]), '0050 close missing at first curve date')
    return pd.DataFrame({'Actual': ac.reindex(s.index, method='ffill'),
                         'Theoretically': th.reindex(s.index, method='ffill'),
                         '0050 return': s / s.iloc[0]})


def run(src, out, log=print, spec=None, strict_window=False):
    """spec: ModelSpec (None = legacy 49). strict_window: every sample date is a loop date (no 2016 filter)
    and must have eligible rows; a buy clamped to the last trading day is rejected."""
    need(not os.path.lexists(out), f'OUT exists, refusing to overwrite: {out}')
    mspec = legacy_spec() if spec is None else spec
    start, sdates, stocks, sstr = load_context(src)
    keys = load_json(src, 'feature_keys.json')
    check_grid(keys, sstr, stocks)
    X = load_features(src, len(keys))
    elig, Xm = gate_and_model_matrix(X, spec)            # dropna(subset=89 to_cf), then model columns
    log('features', X.shape, 'eligible', int(elig.sum()))
    need(elig.any(), 'no eligible rows')
    scores, xgb_ver = predict(os.path.join(src, 'model.json'), Xm, spec)
    need(len(scores) == elig.sum() and np.isfinite(scores).all(), 'missing/nonfinite scores')
    open_ff, close_ff = load_prices(os.path.join(src, 'prices.csv'), start)
    stock_col = stocks * len(sdates)
    ever = set(s for s, e in zip(stock_col, elig) if e)
    open_ff, close_ff, no_price = align_prices(open_ff, close_ff, stocks, ever)
    ret = labels(open_ff[stocks], sdates).reshape(-1)
    ok_nan = label_nan_allowed(open_ff[stocks], sdates).reshape(-1)
    ori_open, ori_close = open_ff.bfill(), close_ff.bfill()

    df = pd.DataFrame({'date': sdates.repeat(len(stocks)), 'stock_id': stock_col, 'label_return': ret,
                       'label_ok': ok_nan})
    sc = df[elig].copy()
    sc['score'] = scores
    sc['rank'] = sc.groupby('date')['score'].rank(ascending=False, method='min').astype(int)
    sc['selected'] = False
    groups = dict(tuple(sc.groupby('date', sort=True)))
    loop_dates = [d for d in groups if strict_window or d >= LOOP_FROM]
    if strict_window:
        empty = [iso(d) for d in sdates if d not in groups]
        need(not empty, f'fixed window: periods without eligible rows {empty[:10]}')
    need(loop_dates, 'no loop dates (>= 2016 with eligible rows)')
    picks, term_nan = [], 0
    for d in loop_dates:
        g = groups[d]
        m = select_top2(g['score'].to_numpy())
        sc.loc[g.index[m], 'selected'] = True
        rets = g['label_return'].to_numpy()[m]
        legit = g['label_ok'].to_numpy()[m]
        need(bool((np.isfinite(rets) | legit).all()), f'missing label for selected stock on {iso(d)}')
        term_nan += int((~np.isfinite(rets)).sum())
        picks.append((g['stock_id'].to_numpy()[m].tolist(), rets))
    bt = backtest(loop_dates, picks, ori_open, ori_close, log)
    if strict_window:
        clamped = [p['signal_date'] for p in bt['periods'] if p.get('buy_clamped')]
        need(not clamped, f'fixed window: no later opening mark for signals {clamped} (clamp refused)')
    last = ori_open.index[-1]
    cv = curves(loop_dates, bt['rs'], bt['myrs'], close_ff['0050'], last)
    log('len(dates)', len(loop_dates))

    loop_set, sel = set(loop_dates), sc['selected'].astype(int).groupby(sc['date']).sum()
    cov = pd.DataFrame({'date': sdates.strftime('%Y-%m-%d'), 'n_keys': len(stocks),
                        'n_eligible': [len(groups[d]) if d in groups else 0 for d in sdates],
                        'n_selected': [int(sel.get(d, 0)) for d in sdates],
                        'in_loop': [d in loop_set for d in sdates],
                        'label_nan': np.isnan(ret.reshape(len(sdates), -1)).sum(axis=1)})
    fin = cv.iloc[-1]
    summary = {
        'status': 'candidate snapshot: local offline legacy reconstruction; no golden-copy or point-in-time claim',
        'resume': fnum(bt['money']),
        'counts': {'sample_dates': len(sdates), 'selected_stocks': len(stocks), 'feature_rows': len(keys),
                   'eligible_rows': int(elig.sum()), 'loop_dates': len(loop_dates),
                   'zero_eligible_dates': int((cov['n_eligible'] == 0).sum()),
                   'buys': sum(r['action'] == 'BUY' for r in bt['ledger']),
                   'clamped_buys': sum(bool(p.get('buy_clamped')) for p in bt['periods']),
                   # terminal signals past the last trading day: trades kept (clamped), legacy plot truncates them
                   'loop_dates_after_last_trading': sum(d > last for d in loop_dates),
                   'curve_dates': len(cv),
                   'selected_nan_labels_legit': term_nan,
                   'stocks_without_price_rows': len(no_price)},
        'final': {'Actual': fnum(fin['Actual']), 'Theoretically': fnum(fin['Theoretically']),
                  '0050 return': fnum(fin['0050 return']), 'final_mycount_truncated': fnum(bt['final_mycount'])},
        'dates': {'first_loop': iso(loop_dates[0]), 'last_loop': iso(loop_dates[-1]),
                  'last_buy': iso(bt['last_buy']), 'last_trading': iso(last)},
        'versions': {'numpy': np.__version__, 'pandas': pd.__version__, 'xgboost': xgb_ver},
        'assumptions': [
            'inputs prepared and hash-verified by caller; raw feature generation not performed here',
            mspec.gate_note,
            mspec.model_note,
            'label: ffill-only selected open, shift(-1) over all trading dates, bfill reindex to ALL sample dates, next-sample ratio; '
            'NaN labels never filled, allowed only when the next sample has no next opening mark',
            'universe stocks without price rows are all-NaN columns (rejected if ever eligible)',
            'selection (result4_1_10): score >= nlargest(2).iloc[-1], ties kept, original stock order',
            ('loop dates: every sample date of the fixed window, each must have eligible rows; clamped buys rejected'
             if strict_window else 'loop dates: sample dates >= 2016-01-01 with eligible rows'),
            'trading anchor = signal date + 1 calendar day: sell at close of last trading day <= signal date, '
            'buy at open of first trading day > signal date or clamp to last trading date (ffill+bfill marks); '
            'signal dates, labels and curve dates are not shifted',
            'fees 3/1000 + 1.425/1000*2*0.6; lots floored to 0.001 via float(int(x*1000))/1000',
            'resume marks last pool at last BUY open without fee; rs/myrs truncated to len(dates)',
            '0050 close (ffill only) divided by 4 through 2025-06-17 inclusive',
            'prices filtered >= start_date; invalid opens assumed removed upstream (SQL)',
        ],
    }

    os.makedirs(out)
    w = lambda frame, name: frame.to_csv(os.path.join(out, name), index=False)
    w(sc.assign(date=sc['date'].dt.strftime('%Y-%m-%d'), score=sc['score'].astype(np.float64))
      [['date', 'stock_id', 'score', 'rank', 'selected', 'label_return']], 'scores.csv')
    w(cov, 'coverage.csv')
    def frame(rows):                      # first-seen column order (old pandas sorts dict keys)
        cols = []
        for r in rows:
            cols.extend(k for k in r if k not in cols)
        return pd.DataFrame(rows, columns=cols)
    w(frame(bt['ledger']), 'ledger.csv')
    w(frame(bt['periods']), 'periods.csv')
    cv.to_csv(os.path.join(out, 'curves.csv'), index_label='date', date_format='%Y-%m-%d')
    with open(os.path.join(out, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    return summary


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    if len(a) != 2:
        print('usage: replay_v3.py DIR OUT', file=sys.stderr)
        return 2
    try:
        run(*a)
    except ReplayError as e:
        print(f'REJECTED: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
