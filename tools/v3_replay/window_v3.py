#!/usr/bin/env python3
"""Fixed-window offline V3 (rich_tanh_v3.py -d 10 --test, GC 89 model): explicit warmup vs backtest period.

python window_v3.py INPUT OUT --warmup-start D --backtest-start D --backtest-end D [--as-of D]
Trading math is replay_v3.run (spec=GC89, strict_window=True); features are full_features.rebuild.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile

import pandas as pd

_FF_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'full_features'))
if os.path.isfile(os.path.join(_FF_DIR, 'full_features.py')) and _FF_DIR not in sys.path:
    sys.path.insert(0, _FF_DIR)                       # tools/full_features (sibling); else PYTHONPATH
import full_features as ff  # noqa: E402
import replay_v3 as rv  # noqa: E402

WARMUP_DAYS = 481   # acc240 = close.shift(240) / (close.shift(480) + close): 481 rows incl. the signal day
INPUTS = ('prices.csv', 'revenues.csv', 'context.json', 'catalog.json', 'columns.json', 'model.json', 'manifest.json')
FORMAL = ('features.f64.bin', 'feature_names.json', 'feature_keys.json', 'context.json')
ISO = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
need = rv.need


def day(s, what):
    need(isinstance(s, str) and ISO.fullmatch(s), f'{what}: need YYYY-MM-DD, got {s!r}')
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise rv.ReplayError(f'{what}: impossible date {s!r}') from None


def tenths(start, end):
    """Every 10th of a month inside [start, end], both inclusive."""
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        d = dt.date(y, m, 10)
        if start <= d <= end:
            out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def read_table(path, cols, lo, hi, cover_lo=False):
    """Raw CSV (stock_id str, float64 round_trip, strict ISO dates), cropped to [lo, hi]; file row order kept.
    cover_lo: the raw file's earliest date must be <= lo (snapshot must cover the requested warmup start)."""
    name = os.path.basename(path)
    try:
        df = pd.read_csv(path, usecols=list(cols), na_values=['\\N'], float_precision='round_trip',
                         dtype=dict({'stock_id': str, 'date': str}, **{c: 'float64' for c in cols[2:]}))
    except ValueError as e:
        raise rv.ReplayError(f'{name}: {e}') from None
    need(not df[['stock_id', 'date']].isna().any().any(), f'{name}: null stock_id/date')
    for s in df['date'].unique():
        day(s, f'{name} date')
    df['date'] = pd.to_datetime(df['date'], format='%Y-%m-%d')
    if cover_lo:
        need(len(df) and df['date'].min() <= pd.Timestamp(lo),
             f'{name}: earliest raw date {df["date"].min().date() if len(df) else None} is after warmup-start {lo}; '
             f'snapshot does not cover the requested warmup')
    keep = (df['date'] >= pd.Timestamp(lo)) & (df['date'] <= pd.Timestamp(hi))
    return df.loc[keep, list(cols)].reset_index(drop=True)


def run(src, out, warmup_start, backtest_start, backtest_end, as_of=None, log=print, indicator_factory=None):
    need(not os.path.lexists(out), f'OUT exists, refusing to overwrite: {out}')
    ws, bs, be = (day(v, k) for k, v in (('warmup-start', warmup_start), ('backtest-start', backtest_start),
                                          ('backtest-end', backtest_end)))
    asof = dt.date.today() if as_of is None else day(as_of, 'as-of')     # validated and recorded only
    need(ws < bs <= be <= asof, f'need warmup_start < backtest_start <= backtest_end <= as_of: {ws} {bs} {be} {asof}')
    sig = [pd.Timestamp(d) for d in tenths(bs, be)]
    need(sig, 'no monthly 10th inside the backtest window')

    path = lambda n: os.path.join(src, n)
    for n in INPUTS:
        need(os.path.isfile(path(n)), f'missing input {n}')
    hashes = {n: sha256(path(n)) for n in INPUTS}
    man = rv.load_json(src, 'manifest.json')
    try:
        want = {n: man['files'][n]['sha256'] for n in ('prices', 'revenues')}
    except (KeyError, TypeError):
        raise rv.ReplayError('manifest.json: need files.prices.sha256 and files.revenues.sha256') from None
    for n, h in want.items():
        need(hashes[n + '.csv'] == h, f'{n}.csv sha256 {hashes[n + ".csv"]} != manifest {h}')
    need(hashes['columns.json'] == rv.GC89_COLUMNS_SHA256 and rv.load_json(src, 'columns.json') == rv.TO_CF,
         'columns.json is not the checked GC 89 to_cf file')
    need(hashes['model.json'] == rv.GC89.sha256, f'model.json sha256 {hashes["model.json"]} != GC 89 {rv.GC89.sha256}')
    ctx = rv.load_json(src, 'context.json')
    need(isinstance(ctx, dict) and ctx.get('revenue_shift') is False and type(ctx.get('month_offset_days')) is int
         and ctx['month_offset_days'] == 0, 'context: only revenue_shift=false and month_offset_days=0 allowed')
    cat = rv.load_json(src, 'catalog.json')
    need(isinstance(cat, dict) and 'features' in cat, 'catalog.json: need object with "features"')

    # crop raw tables to [warmup_start, backtest_end] before any fill/feature/label/accounting
    prices = read_table(path('prices.csv'), ff.PRICE_COLUMNS, ws, be, cover_lo=True)
    revs = read_table(path('revenues.csv'), ff.REVENUE_COLUMNS, ws, be)
    cal = pd.DatetimeIndex(prices.loc[prices['stock_id'] == '0050', 'date'].unique()).sort_values()
    need(len(cal) and cal[-1] == pd.Timestamp(be), f'backtest-end {be} must be a 0050 trading day with prices')
    need(sig[-1] < cal[-1], f'signal {rv.iso(sig[-1])} has no later opening mark inside the window (no clamp)')
    warm = int(prices.loc[prices['date'] <= sig[0], 'date'].nunique())   # market-union calendar = full_features index
    need(warm >= WARMUP_DAYS, f'warmup too short: {warm} market-union trading days through first signal '
                              f'{rv.iso(sig[0])}, need {WARMUP_DAYS}')
    rev_days = set(revs['date'])
    miss = [rv.iso(s) for s in sig if s not in rev_days]
    need(not miss, f'no revenue mark for periods {miss[:10]}')

    ctx = dict(ctx, start_date=ws.isoformat(), sample_dates=[rv.iso(s) for s in sig])
    try:
        X, keys, names, rep = ff.rebuild(prices, revs, ctx, cat['features'], indicator_factory)
    except ff.RebuildError as e:
        raise rv.ReplayError(f'full_features: {e}') from None
    need(all(rep['inputs'][t]['frame']['direction'] == 'ascending' for t in ('prices', 'revenues')),
         'feature calendars must be ascending')
    need(rep['ta']['error_count'] == 0, f'TA errors: {rep["ta"]["errors"][:3]}')
    log('window', ctx['start_date'], ctx['sample_dates'], 'features', X.shape)

    tmp = tempfile.mkdtemp(prefix='.window_v3-', dir=os.path.dirname(os.path.abspath(out)))
    try:
        inp, res = os.path.join(tmp, 'in'), os.path.join(tmp, 'out')
        os.mkdir(inp)
        X.astype('<f8').tofile(os.path.join(inp, 'features.f64.bin'))
        for n, v in (('feature_names', names), ('feature_keys', [list(k) for k in keys]), ('context', ctx)):
            with open(os.path.join(inp, n + '.json'), 'w', encoding='utf-8') as f:
                json.dump(v, f, ensure_ascii=False, indent=1)
        for n in ('model.json', 'columns.json'):
            shutil.copyfile(path(n), os.path.join(inp, n))
        px = prices[['stock_id', 'date', 'open', 'close']]
        px.assign(date=px['date'].dt.strftime('%Y-%m-%d')).to_csv(
            os.path.join(inp, 'prices.csv'), index=False, float_format='%.17g')       # exact float64 round trip
        summary = rv.run(inp, res, log=log, spec=rv.GC89, strict_window=True)
        for n in FORMAL:
            os.replace(os.path.join(inp, n), os.path.join(res, n))
        info = {
            'status': 'fixed-window offline V3 (GC 89); local reconstruction, no golden-copy or point-in-time claim',
            'as_of': asof.isoformat(),
            'window': {'warmup_start': ws.isoformat(), 'backtest_start': bs.isoformat(),
                       'backtest_end': be.isoformat(), 'signals': ctx['sample_dates']},
            'warmup': {'calendar': 'market_union', 'trading_days_through_first_signal': warm, 'required': WARMUP_DAYS,
                       'price_rows_before_backtest': int((prices['date'] < pd.Timestamp(bs)).sum())},
            'rows_in_window': {'prices': len(prices), 'revenues': len(revs),
                               '0050_first': rv.iso(cal[0]), '0050_last': rv.iso(cal[-1])},
            'model': {'sha256': rv.GC89.sha256, 'columns_sha256': rv.GC89_COLUMNS_SHA256,
                      'rounds': rv.GC89.rounds, 'features': len(rv.GC89.features)},
            'inputs_sha256': hashes,
            'tools_sha256': {os.path.basename(p): sha256(p) for p in (ff.__file__, rv.__file__, __file__)},
            'feature_runtime': rep['runtime'],
            'final': summary['final'],
        }
        with open(os.path.join(res, 'run.json'), 'w', encoding='utf-8') as f:
            json.dump(info, f, ensure_ascii=False, indent=1)
        need(not os.path.lexists(out), f'OUT appeared during run: {out}')
        os.rename(res, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return info


def main(argv=None):
    p = argparse.ArgumentParser(description='fixed-window offline V3 (GC 89 model)')
    p.add_argument('input')
    p.add_argument('out')
    for k in ('--warmup-start', '--backtest-start', '--backtest-end'):
        p.add_argument(k, required=True)
    p.add_argument('--as-of', help='execution date (default today); validation/record only')
    a = p.parse_args(argv)
    try:
        run(a.input, a.out, a.warmup_start, a.backtest_start, a.backtest_end, a.as_of)
    except (rv.ReplayError, ValueError, OSError) as e:
        print(f'REJECTED: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
