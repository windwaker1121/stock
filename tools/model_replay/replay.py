#!/usr/bin/env python3
"""Offline real-XGBoost model replay and score/selection comparison.

Subcommands: ``pickle`` (trusted baseline replay + JSON export), ``json``
(replay of the exported JSON model, e.g. under another runtime) and
``compare`` (stdlib-only report comparison).  numpy/pandas/xgboost are
imported lazily inside ``_runtime`` so the comparator works without them.
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import pickle
import re
import struct
import sys

SCHEMA = 'real-model-replay/1'
COMPARE_SCHEMA = 'real-model-replay-compare/1'
HASH_KEYS = ('package', 'matrix', 'source_pickle', 'exported_json')
# Exact key set of ``checks`` per report mode; every value must be literally true.
REQUIRED_CHECKS = {'pickle': ('repeat', 'booster', 'json_roundtrip'),
                   'json': ('repeat', 'booster')}
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')
_pickle_loads = pickle.loads  # module-level hook: tests assert it is never reached


class ReplayError(Exception):
    def __init__(self, phase, message):
        Exception.__init__(self, message)
        self.phase, self.message = phase, message


def _req(cond, phase, message):
    if not cond:
        raise ReplayError(phase, message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def is_hex(value):
    return isinstance(value, str) and bool(_HEX.match(value))


def _is_int(value):
    return type(value) is int  # rejects bool


def _tname(obj):
    return '%s.%s' % (type(obj).__module__, type(obj).__name__)


def _clean(exc):
    return ' '.join(('%s: %s' % (type(exc).__name__, exc)).split())[:500]


# ---------------------------------------------------------------- strict I/O
def loads_strict(data, phase):
    """Parse JSON bytes; reject duplicate keys, NaN/Infinity and float overflow."""
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError('duplicate key %r' % key)
            out[key] = value
        return out

    def const(name):
        raise ValueError('non-finite constant %s' % name)

    def flt(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError('float overflow %s' % text[:40])
        return value

    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=pairs,
                          parse_constant=const, parse_float=flt)
    except ValueError as exc:
        raise ReplayError(phase, 'invalid JSON: %s' % ' '.join(str(exc).split()))


def dumps(obj):
    return json.dumps(obj, allow_nan=False, sort_keys=True, indent=1) + '\n'


def read_file(path, phase):
    try:
        with open(path, 'rb') as fh:
            return fh.read()
    except OSError as exc:
        raise ReplayError(phase, 'cannot read %s: %s' % (path, exc.strerror or exc))


def read_verified(path, expected, phase):
    """Read bytes once and verify sha256 BEFORE any parsing/unpickling."""
    _req(is_hex(expected), phase, 'expected sha256 must be 64 lowercase hex chars')
    data = read_file(path, phase)
    actual = sha256(data)
    _req(actual == expected, phase, 'sha256 mismatch: expected %s, got %s' % (expected, actual))
    return data


def write_new(path, data):
    with open(path, 'xb') as fh:  # never overwrite
        fh.write(data.encode('utf-8') if isinstance(data, str) else data)


# ---------------------------------------------------------------- validation
def _valid_date(text):
    if not _DATE.match(text):
        return False
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%d').strftime('%Y-%m-%d') == text
    except ValueError:
        return False


def check_features(value, phase):
    _req(isinstance(value, list) and value and all(isinstance(x, str) and x for x in value),
         phase, 'feature_names must be a non-empty list of non-empty strings')
    _req(len(set(value)) == len(value), phase, 'feature_names contain duplicates')
    return value


def check_row_keys(value, phase):
    _req(isinstance(value, list) and value, phase, 'row_keys must be a non-empty list')
    prev = None
    for i, key in enumerate(value):
        _req(isinstance(key, list) and len(key) == 2 and all(isinstance(x, str) for x in key)
             and key[1], phase, 'row_keys[%d] must be [YYYY-MM-DD, stock_id] strings' % i)
        _req(_valid_date(key[0]), phase, 'row_keys[%d] has invalid date %r' % (i, key[0]))
        cur = (key[0], key[1])
        _req(prev is None or prev < cur, phase,
             'row_keys[%d] is duplicated or not in (date, stock_id) ascending order' % i)
        prev = cur
    return value


def check_shape(value, phase):
    _req(isinstance(value, list) and len(value) == 2 and all(_is_int(x) and x >= 1 for x in value),
         phase, 'shape must be [N, F] with positive non-bool integers')
    return value


def validate_package(pkg):
    p = 'package'
    _req(isinstance(pkg, dict), p, 'package must be a JSON object')
    _req(_is_int(pkg.get('schema_version')) and pkg['schema_version'] == 1, p, 'schema_version must be 1')
    _req(pkg.get('baseline_mode') == 'legacy_compatibility', p, 'baseline_mode must be legacy_compatibility')
    feats = check_features(pkg.get('feature_names'), p)
    gate = pkg.get('gate_features')
    _req(isinstance(gate, list) and gate and all(isinstance(x, str) and x for x in gate) and len(set(gate)) == len(gate),
         p, 'gate_features must be a list of unique strings')
    _req(set(feats).issubset(gate), p, 'feature_names must be a subset of gate_features')
    _req(pkg.get('matrix_dtype') == '<f8', p, "matrix_dtype must be '<f8'")
    _req(isinstance(pkg.get('preprocessing_id'), str) and pkg['preprocessing_id'], p,
         'preprocessing_id must be a non-empty string')
    _req(pkg.get('nan_policy') == 'allow', p, "nan_policy must be 'allow'")
    arts = pkg.get('artifacts')
    _req(isinstance(arts, dict) and is_hex(arts.get('active_model')), p,
         'artifacts.active_model must be a sha256 hex string')
    n, f = check_shape(pkg.get('shape'), p)
    _req(f == len(feats), p, 'shape F=%d != len(feature_names)=%d' % (f, len(feats)))
    _req(is_hex(pkg.get('matrix_sha256')), p, 'matrix_sha256 must be a sha256 hex string')
    keys = check_row_keys(pkg.get('row_keys'), p)
    _req(len(keys) == n, p, 'len(row_keys)=%d != N=%d' % (len(keys), n))
    return pkg


def read_matrix(path, pkg):
    data = read_file(path, 'matrix')
    n, f = pkg['shape']
    _req(len(data) == n * f * 8, 'matrix', 'matrix byte length %d != N*F*8=%d' % (len(data), n * f * 8))
    _req(sha256(data) == pkg['matrix_sha256'], 'matrix', 'matrix sha256 mismatch')
    return data


def _f32_exact(value):
    if type(value) is not float or not math.isfinite(value):
        return False
    try:
        return struct.unpack('<f', struct.pack('<f', value))[0] == value
    except (OverflowError, struct.error):
        return False


def pack_f32(values):
    return struct.pack('<%df' % len(values), *values)


def validate_report(rep, label='report'):
    """Validate a successful replay report (stdlib only)."""
    _req(isinstance(rep, dict), label, 'report must be a JSON object')
    _req(rep.get('schema') == SCHEMA, label, 'schema must be %s' % SCHEMA)
    _req(rep.get('status') == 'ok', label, 'status must be ok')
    mode = rep.get('mode')
    _req(isinstance(mode, str) and mode in REQUIRED_CHECKS, label, 'mode must be pickle or json')
    hashes = rep.get('hashes')
    _req(isinstance(hashes, dict) and set(hashes) == set(HASH_KEYS)
         and all(is_hex(hashes[k]) for k in HASH_KEYS), label,
         'hashes must contain exactly %s as sha256 hex' % ', '.join(HASH_KEYS))
    feats = check_features(rep.get('feature_names'), label)
    keys = check_row_keys(rep.get('row_keys'), label)
    n, f = check_shape(rep.get('shape'), label)
    _req(n == len(keys) and f == len(feats), label, 'shape inconsistent with row_keys/feature_names')
    _req(rep.get('prediction_dtype') == '<f4', label, "prediction_dtype must be '<f4'")
    preds = rep.get('predictions')
    _req(isinstance(preds, list) and len(preds) == n, label, 'predictions must be a list of length N')
    for i, v in enumerate(preds):
        _req(_f32_exact(v), label, 'predictions[%d] is not a finite float32-exact float' % i)
    _req(is_hex(rep.get('predictions_sha256')) and sha256(pack_f32(preds)) == rep['predictions_sha256'],
         label, 'predictions_sha256 mismatch')
    ex = rep.get('execution')
    rng = ex.get('iteration_range') if isinstance(ex, dict) else None
    _req(isinstance(rng, list) and len(rng) == 2 and all(_is_int(x) and x >= 0 for x in rng)
         and rng[0] == 0, label, 'execution.iteration_range must start at 0 and have a non-negative stop')
    checks = rep.get('checks')
    _req(isinstance(checks, dict) and set(checks) == set(REQUIRED_CHECKS[mode]), label,
         'checks must contain exactly %s for mode %s' % (', '.join(REQUIRED_CHECKS[mode]), mode))
    for k, v in checks.items():
        _req(v is True, label, 'check %s is not true' % k)
    return rep


# ------------------------------------------------------------ xgboost runtime
def _runtime():
    import numpy as np
    import pandas as pd
    import xgboost as xgb
    return np, pd, xgb


def decode_matrix(data, pkg, np, pd):
    n, f = pkg['shape']
    arr = np.frombuffer(data, dtype='<f8').reshape(n, f).astype(np.float64)  # owned copy
    _req(not bool(np.isinf(arr).any()), 'matrix', 'matrix contains Inf (NaN allowed, Inf forbidden)')
    frame = pd.DataFrame(arr, columns=list(pkg['feature_names']))
    _req(all(str(t) == 'float64' for t in frame.dtypes), 'matrix', 'frame dtype is not float64')
    return frame


def force_cpu(model, xgb):
    """Force CPU single-thread execution without touching trees/weights."""
    params = {'nthread': 1}
    model.n_jobs = 1
    if int(xgb.__version__.split('.')[0]) < 2:
        model.predictor, model.gpu_id = 'cpu_predictor', -1
        params.update(predictor='cpu_predictor', gpu_id=-1)
    else:
        model.device = 'cpu'
        params['device'] = 'cpu'
    model.get_booster().set_param(params)
    return params


def prepare(model, pkg, xgb):
    booster = model.get_booster()
    before = json.loads(booster.save_config())
    params = force_cpu(model, xgb)
    after = json.loads(booster.save_config())
    learner = after.get('learner', {})
    name = learner.get('gradient_booster', {}).get('name')
    _req(name == 'gbtree', 'model', 'booster %r unsupported in this stage (gbtree only)' % name)
    names = booster.feature_names
    _req(names is not None and list(names) == list(pkg['feature_names']), 'features',
         'booster.feature_names differ from package feature_names (no intersection performed)')
    nf = int(booster.num_features())
    _req(nf == pkg['shape'][1], 'features', 'booster.num_features=%d != F=%d' % (nf, pkg['shape'][1]))
    try:  # mirror the sklearn wrapper default iteration range
        best = int(model.best_iteration)
        rng = [0, best + 1]
    except AttributeError:
        best, rng = None, [0, 0]
    info = {'booster': name, 'num_features': nf, 'num_boosted_rounds': int(booster.num_boosted_rounds()),
            'best_iteration': best, 'booster_attributes': booster.attributes(),
            'config_before': before, 'config_after': after}
    execution = {'n_jobs': 1, 'dmatrix_nthread': 1, 'booster_params': params, 'iteration_range': rng,
                 'missing': repr(model.missing),
                 'effective_cpu_controls': {
                     'wrapper_n_jobs': model.n_jobs,
                     'generic_param': learner.get('generic_param'),
                     'gbtree_train_param': learner.get('gradient_booster', {}).get('gbtree_train_param')}}
    return info, execution


def _pred_bytes(pred, n, np, what):
    shape = getattr(pred, 'shape', None)
    _req(shape == (n,), 'predict', '%s shape %r != (%d,)' % (what, shape, n))
    _req(pred.dtype == np.float32, 'predict', '%s dtype %s != float32' % (what, pred.dtype))
    _req(bool(np.isfinite(pred).all()), 'predict', '%s contains non-finite values' % what)
    return pred.astype('<f4').tobytes()


def predict_checks(model, frame, rng, np, xgb):
    n = len(frame)
    first = _pred_bytes(model.predict(frame), n, np, 'wrapper.predict')
    again = _pred_bytes(model.predict(frame), n, np, 'repeated wrapper.predict')
    _req(again == first, 'repeat', 'repeated wrapper.predict bytes differ')
    dm = xgb.DMatrix(frame, feature_names=list(frame.columns), nthread=1, missing=model.missing)
    raw = _pred_bytes(model.get_booster().predict(dm, iteration_range=tuple(rng)), n, np, 'booster.predict')
    if raw != first:
        bad = sum(1 for i in range(0, len(raw), 4) if raw[i:i + 4] != first[i:i + 4])
        raise ReplayError('booster', 'booster.predict(DMatrix, iteration_range=%s) differs from '
                                     'wrapper.predict in %d rows' % (rng, bad))
    return first


def _report(mode, hashes, pkg, rt, execution, model, pred, checks):
    np, pd, xgb = rt
    return {'schema': SCHEMA, 'status': 'ok', 'mode': mode, 'hashes': hashes,
            'runtime': {'python': sys.version.split()[0], 'numpy': np.__version__,
                        'pandas': pd.__version__, 'xgboost': xgb.__version__,
                        'sklearn': getattr(sys.modules.get('sklearn'), '__version__', None)},
            'execution': execution, 'model': model, 'feature_names': pkg['feature_names'],
            'row_keys': pkg['row_keys'], 'shape': pkg['shape'], 'prediction_dtype': '<f4',
            'predictions': list(struct.unpack('<%df' % (len(pred) // 4), pred)),
            'predictions_sha256': sha256(pred), 'checks': checks}


def _load_inputs(args, ctx):
    ctx['phase'] = 'package'
    pkg = validate_package(loads_strict(
        read_verified(args.package, args.expected_package_sha256, 'package'), 'package'))
    ctx['phase'] = 'matrix'
    return pkg, args.expected_package_sha256, read_matrix(args.matrix, pkg)


def run_pickle(args, ctx):
    ctx['phase'] = 'args'
    _req(args.allow_trusted_model_pickle, 'args',
         '--allow-trusted-model-pickle is required; only a caller-isolated trusted pickle may be loaded')
    pkg, pkg_hash, mat = _load_inputs(args, ctx)
    ctx['phase'] = 'model_hash'
    source = pkg['artifacts']['active_model']
    blob = read_verified(args.model, source, 'model_hash')
    ctx['phase'] = 'runtime'
    rt = _runtime()
    np, pd, xgb = rt
    frame = decode_matrix(mat, pkg, np, pd)
    ctx['phase'] = 'unpickle'
    obj = _pickle_loads(blob)
    _req(isinstance(obj, list) and len(obj) > 0, 'unpickle', 'model pickle must be a non-empty list')
    model = obj[0]
    _req(type(model) is xgb.XGBRegressor, 'unpickle',
         'list[0] is %s, expected xgboost.XGBRegressor' % _tname(model))
    ctx['phase'] = 'model'
    info, execution = prepare(model, pkg, xgb)
    info.update(collection_len=len(obj), index=0, type=_tname(model))
    ctx['phase'] = 'predict'
    pred = predict_checks(model, frame, execution['iteration_range'], np, xgb)
    ctx['phase'] = 'export'
    path = os.path.join(args.output, 'model.json')
    _req(not os.path.lexists(path), 'export', 'model.json already exists in output')
    model.save_model(path)
    json_hash = sha256(read_file(path, 'export'))
    ctx['phase'] = 'roundtrip'
    fresh = xgb.XGBRegressor()
    fresh.load_model(path)
    finfo, fexec = prepare(fresh, pkg, xgb)
    _req(finfo['best_iteration'] == info['best_iteration']
         and fexec['iteration_range'] == execution['iteration_range'], 'roundtrip',
         'JSON-reloaded best_iteration/iteration_range differ: %s vs %s'
         % (fexec['iteration_range'], execution['iteration_range']))
    _req(predict_checks(fresh, frame, fexec['iteration_range'], np, xgb) == pred, 'roundtrip',
         'JSON-reloaded model predictions differ from pickle wrapper predictions')
    info['json_roundtrip'] = {k: finfo[k] for k in ('best_iteration', 'num_boosted_rounds',
                                                     'booster_attributes')}
    hashes = {'package': pkg_hash, 'matrix': pkg['matrix_sha256'], 'source_pickle': source,
              'exported_json': json_hash}
    return _report('pickle', hashes, pkg, rt, execution, info, pred,
                   {'repeat': True, 'booster': True, 'json_roundtrip': True})


def run_json(args, ctx):
    pkg, pkg_hash, mat = _load_inputs(args, ctx)
    ctx['phase'] = 'reference'
    ref = validate_report(loads_strict(read_verified(
        args.reference, args.expected_reference_sha256, 'reference'), 'reference'), 'reference')
    h = ref['hashes']
    _req(ref['mode'] == 'pickle', 'reference', 'reference must be a pickle-mode baseline report')
    _req(h['package'] == pkg_hash and h['matrix'] == pkg['matrix_sha256'], 'reference',
         'reference package/matrix identity differs')
    _req(h['source_pickle'] == pkg['artifacts']['active_model'], 'reference',
         'reference source_pickle differs from package artifacts.active_model')
    _req(ref['feature_names'] == pkg['feature_names'] and ref['row_keys'] == pkg['row_keys']
         and ref['shape'] == pkg['shape'], 'reference', 'reference features/row_keys/shape differ')
    ctx['phase'] = 'model_hash'
    blob = read_verified(args.model, h['exported_json'], 'model_hash')
    ctx['phase'] = 'runtime'
    rt = _runtime()
    np, pd, xgb = rt
    frame = decode_matrix(mat, pkg, np, pd)
    ctx['phase'] = 'load_json'
    path = os.path.join(args.output, 'verified_model.json')  # private copy of verified bytes
    write_new(path, blob)
    _req(sha256(read_file(path, 'load_json')) == h['exported_json'], 'load_json', 'copied model hash changed')
    model = xgb.XGBRegressor()
    model.load_model(path)
    ctx['phase'] = 'model'
    info, execution = prepare(model, pkg, xgb)
    info.update(type=_tname(model), source='json')
    _req(execution['iteration_range'] == ref['execution']['iteration_range'], 'model',
         'iteration_range %s differs from reference %s'
         % (execution['iteration_range'], ref['execution']['iteration_range']))
    ctx['phase'] = 'predict'
    pred = predict_checks(model, frame, execution['iteration_range'], np, xgb)
    return _report('json', dict(h), pkg, rt, execution, info, pred, {'repeat': True, 'booster': True})


# ------------------------------------------------------------------ compare
def _tol(value, name):
    _req(type(value) in (int, float) and math.isfinite(value) and value >= 0, 'args',
         '%s must be a finite non-negative number' % name)
    return float(value)


def per_date(keys, preds):
    """Source rule: select score >= second-highest score of the date (all ties kept)."""
    groups = {}
    for (date, stock), value in zip(keys, preds):
        groups.setdefault(date, []).append((stock, value))
    out = []
    for date, items in groups.items():
        _req(len(items) >= 2, 'selection', 'date %s has %d stock(s); at least 2 required' % (date, len(items)))
        scores = sorted((v for _, v in items), reverse=True)
        second = scores[1]
        order = [s for s, _ in sorted(items, key=lambda t: (-t[1], t[0]))]
        selected = sorted(s for s, v in items if v >= second)
        out.append({'date': date, 'threshold': second, 'second_score': second,
                    'selected': selected, 'count_selected': len(selected),
                    'ties_at_second': sum(1 for _, v in items if v == second),
                    'gap_2nd_3rd': (second - scores[2]) if len(scores) > 2 else None,
                    'fixed_top2': order[:2], 'rank_order': order})
    return out


def compare_reports(left, right, atol=0.0, rtol=0.0, allow_rank_changes=False):
    atol, rtol = _tol(atol, 'atol'), _tol(rtol, 'rtol')
    validate_report(left, 'left')
    validate_report(right, 'right')
    for k in HASH_KEYS:
        _req(left['hashes'][k] == right['hashes'][k], 'identity', '%s hash differs between reports' % k)
    for k in ('feature_names', 'row_keys', 'shape'):
        _req(left[k] == right[k], 'identity', '%s differ between reports (order matters)' % k)
    _req(left['execution']['iteration_range'] == right['execution']['iteration_range'], 'identity',
         'iteration_range differs between reports')
    a, b = left['predictions'], right['predictions']
    diffs = [abs(x - y) for x, y in zip(a, b)]
    bits = sum(1 for x, y in zip(a, b) if struct.pack('<f', x) != struct.pack('<f', y))
    outside = sum(1 for x, d in zip(a, diffs) if not d <= atol + rtol * abs(x))
    ls, rs = per_date(left['row_keys'], a), per_date(right['row_keys'], b)
    pairs = list(zip(ls, rs))
    sel = [l['date'] for l, r in pairs if l['selected'] != r['selected']]
    top2 = [l['date'] for l, r in pairs if l['fixed_top2'] != r['fixed_top2']]
    ranks = [{'date': l['date'], 'changed_positions':
              sum(1 for p, q in zip(l['rank_order'], r['rank_order']) if p != q)}
             for l, r in pairs if l['rank_order'] != r['rank_order']]
    flags = {'exact_bits': bits == 0, 'numerical': outside == 0, 'selection': not sel,
             'rank': not ranks, 'fixed_top2': not top2}
    passed = flags['numerical'] and flags['selection'] and (flags['rank'] or allow_rank_changes)

    def strip(d):
        return {k: v for k, v in d.items() if k != 'rank_order'}
    return {'schema': COMPARE_SCHEMA, 'status': 'pass' if passed else 'fail', 'flags': flags,
            'tolerance': {'atol': atol, 'rtol': rtol}, 'allow_rank_changes': bool(allow_rank_changes),
            'identity': {'hashes': left['hashes'], 'modes': [left['mode'], right['mode']],
                         'runtimes': [left.get('runtime'), right.get('runtime')]},
            'numeric': {'n': len(a), 'bit_differing_count': bits, 'outside_tolerance_count': outside,
                        'value_differing_count': sum(x != y for x, y in zip(a, b)),
                        'max_abs_diff': max(diffs), 'rmse': math.sqrt(sum(d * d for d in diffs) / len(diffs))},
            'selection': {'mismatched_dates': sel, 'fixed_top2_mismatched_dates': top2,
                          'rank_changed_dates': ranks,
                          'per_date': [{'date': l['date'], 'left': strip(l), 'right': strip(r)}
                                       for l, r in pairs]}}


# ---------------------------------------------------------------------- CLI
class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ReplayError('args', message)


def build_parser():
    ap = _Parser(prog='replay.py', description='Offline real XGBoost replay/compare')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('pickle', 'json'):
        sp = sub.add_parser(name)
        for opt in ('--package', '--expected-package-sha256', '--matrix', '--model', '--output'):
            sp.add_argument(opt, required=True)
        if name == 'pickle':
            sp.add_argument('--allow-trusted-model-pickle', action='store_true')
        else:
            sp.add_argument('--reference', required=True)
            sp.add_argument('--expected-reference-sha256', required=True)
    sp = sub.add_parser('compare')
    for opt in ('--left', '--right', '--output'):
        sp.add_argument(opt, required=True)
    sp.add_argument('--atol', type=float, default=0.0)
    sp.add_argument('--rtol', type=float, default=0.0)
    sp.add_argument('--allow-rank-changes', action='store_true')
    return ap


def _emit(obj):
    print(json.dumps(obj, sort_keys=True, allow_nan=False))


def _error(schema, status, mode, phase, message):
    return {'schema': schema, 'status': status, 'mode': mode, 'phase': phase, 'message': message}


def cmd_replay(args):
    try:
        os.mkdir(args.output)  # must be new; existing paths are never touched
    except OSError as exc:
        _emit(_error(SCHEMA, 'error', args.cmd, 'output', 'cannot create new output dir: %s' % _clean(exc)))
        return 2
    ctx = {'phase': 'init'}
    try:
        report, code = (run_pickle if args.cmd == 'pickle' else run_json)(args, ctx), 0
    except ReplayError as exc:
        report, code = _error(SCHEMA, 'error', args.cmd, exc.phase, exc.message), 2
    except Exception as exc:  # explicit failure, never fake success
        report, code = _error(SCHEMA, 'error', args.cmd, ctx['phase'], _clean(exc)), 2
    path = os.path.join(args.output, 'report.json')
    try:
        write_new(path, dumps(report))
    except Exception as exc:
        report, code = _error(SCHEMA, 'error', args.cmd, 'write_report', _clean(exc)), 2
    _emit(report if code else {'status': 'ok', 'report': path,
                               'predictions_sha256': report['predictions_sha256']})
    return code


def cmd_compare(args):
    try:
        _req(not os.path.lexists(args.output), 'output', 'output already exists; refusing to modify')
        left = loads_strict(read_file(args.left, 'left'), 'left')
        right = loads_strict(read_file(args.right, 'right'), 'right')
        result = compare_reports(left, right, args.atol, args.rtol, args.allow_rank_changes)
        write_new(args.output, dumps(result))
    except Exception as exc:
        phase, msg = (exc.phase, exc.message) if isinstance(exc, ReplayError) else ('compare', _clean(exc))
        err = _error(COMPARE_SCHEMA, 'invalid', 'compare', phase, msg)
        if phase != 'output' and not os.path.lexists(args.output):
            try:
                write_new(args.output, dumps(err))
            except OSError:
                pass
        _emit(err)
        return 2
    _emit({'status': result['status'], 'flags': result['flags'], 'output': args.output})
    return 0 if result['status'] == 'pass' else 1


def main(argv=None):
    try:
        args = build_parser().parse_args(argv)
    except ReplayError as exc:
        _emit(_error(SCHEMA, 'error', None, exc.phase, exc.message))
        return 2
    return cmd_compare(args) if args.cmd == 'compare' else cmd_replay(args)


if __name__ == '__main__':
    sys.exit(main())
