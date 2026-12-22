"""Synthetic stdlib-only tests for replay.py (no numpy/xgboost, no training)."""
import contextlib
import copy
import hashlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import replay  # noqa: E402

D1, D2 = '2024-01-02', '2024-01-03'
HASHES = {'package': 'a' * 64, 'matrix': 'b' * 64, 'source_pickle': 'c' * 64, 'exported_json': 'd' * 64}


def f32(x):
    return struct.unpack('<f', struct.pack('<f', x))[0]


def keys(date, stocks):
    return [[date, s] for s in stocks]


def rehash(rep):
    rep['predictions_sha256'] = hashlib.sha256(replay.pack_f32(rep['predictions'])).hexdigest()
    return rep


def make_report(row_keys, preds, mode='pickle', features=('f1', 'f2'), hashes=None):
    rep = {'schema': replay.SCHEMA, 'status': 'ok', 'mode': mode, 'hashes': dict(hashes or HASHES),
           'runtime': {'xgboost': 'synthetic'}, 'execution': {'iteration_range': [0, 0]},
           'feature_names': list(features), 'row_keys': [list(k) for k in row_keys],
           'shape': [len(row_keys), len(features)], 'prediction_dtype': '<f4',
           'predictions': [float(p) for p in preds],
           'checks': {k: True for k in replay.REQUIRED_CHECKS[mode]}}
    return rehash(rep)


def cmp(left, right, **kw):
    return replay.compare_reports(left, right, **kw)


def run_main(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = replay.main(argv)
    return code, json.loads(out.getvalue())


class CompareTests(unittest.TestCase):
    K3 = keys(D1, 'ABC')

    def assertInvalid(self, left, right, phase=None, **kw):
        with self.assertRaises(replay.ReplayError) as cm:
            cmp(left, right, **kw)
        if phase:
            self.assertEqual(cm.exception.phase, phase)

    def test_equal_reports_pass_exact(self):
        left = make_report(self.K3 + keys(D2, 'AB'), [1.0, 0.5, 0.25, 2.0, -1.0])
        right = make_report(self.K3 + keys(D2, 'AB'), [1.0, 0.5, 0.25, 2.0, -1.0], mode='json')
        res = cmp(left, right)
        self.assertEqual(res['status'], 'pass')
        self.assertTrue(all(res['flags'].values()))
        self.assertEqual(res['numeric']['max_abs_diff'], 0.0)
        self.assertEqual(res['selection']['per_date'][0]['left']['selected'], ['A', 'B'])

    def test_identity_changes_rejected(self):
        left = make_report(self.K3, [1.0, 0.5, 0.25])
        for key in replay.HASH_KEYS:
            with self.subTest(key=key):
                right = copy.deepcopy(left)
                right['hashes'][key] = 'e' * 64
                self.assertInvalid(left, right, 'identity')
        right = copy.deepcopy(left)
        right['execution']['iteration_range'] = [0, 5]
        self.assertInvalid(left, right, 'identity')

    def test_row_keys_duplicate_order_and_date_rejected(self):
        for bad in (keys(D1, 'AAB'), keys(D1, 'BAC'), keys(D2, 'A') + keys(D1, 'BC'),
                    keys('2024-02-30', 'ABC'), [[D1, 'A'], [D1, 'B'], [D1, 7]]):
            with self.subTest(bad=bad):
                rep = make_report(self.K3, [1.0, 0.5, 0.25])
                rep['row_keys'] = bad
                self.assertInvalid(rep, make_report(self.K3, [1.0, 0.5, 0.25]), 'left')

    def test_feature_order_or_duplicates_rejected(self):
        left = make_report(self.K3, [1.0, 0.5, 0.25])
        self.assertInvalid(left, make_report(self.K3, [1.0, 0.5, 0.25], features=('f2', 'f1')), 'identity')
        self.assertInvalid(left, make_report(self.K3, [1.0, 0.5, 0.25], features=('f1', 'f1')), 'right')

    def test_invalid_default_iteration_range_rejected_even_when_both_match(self):
        for rng in ([1, 0], [2, 1], [0, -1], [False, 2]):
            with self.subTest(rng=rng):
                rep = make_report(self.K3, [1.0, 0.5, 0.25])
                rep['execution']['iteration_range'] = rng
                self.assertInvalid(rep, copy.deepcopy(rep), 'left')

    def test_bad_hash_and_prediction_length_rejected(self):
        good = make_report(self.K3, [1.0, 0.5, 0.25])
        bad_hash = copy.deepcopy(good)
        bad_hash['predictions_sha256'] = 'e' * 64
        upper = copy.deepcopy(good)
        upper['predictions_sha256'] = upper['predictions_sha256'].upper()
        short = rehash(dict(copy.deepcopy(good), predictions=[1.0, 0.5]))
        for bad in (bad_hash, upper, short):
            self.assertInvalid(good, bad, 'right')

    def test_nonfinite_overflow_and_non_f32_rejected(self):
        for text in (b'{"a": NaN}', b'{"a": Infinity}', b'{"a": 1e400}', b'{"a": 1, "a": 2}', b'\xff'):
            with self.subTest(text=text), self.assertRaises(replay.ReplayError):
                replay.loads_strict(text, 'x')
        good = make_report(self.K3, [1.0, 0.5, 0.25])
        for value in (1e39, 0.1, float('inf'), float('nan')):
            with self.subTest(value=value):
                bad = copy.deepcopy(good)
                bad['predictions'][1] = value
                self.assertInvalid(good, bad, 'right')

    def test_bool_and_int_scores_rejected(self):
        good = make_report(self.K3, [1.0, 0.5, 0.25])
        for value in (True, 1, '1.0', None):
            bad = copy.deepcopy(good)
            bad['predictions'][0] = value
            self.assertInvalid(good, bad, 'right')

    def test_failed_status_or_checks_rejected(self):
        good = make_report(self.K3, [1.0, 0.5, 0.25])
        mutations = [lambda r: r.update(status='error'), lambda r: r.update(schema='other/1'),
                     lambda r: r['checks'].update(repeat=False), lambda r: r['checks'].update(booster=1),
                     lambda r: r['checks'].pop('json_roundtrip'), lambda r: r['checks'].update(extra=True),
                     lambda r: r.update(mode='json')]  # json mode must not carry json_roundtrip
        for i, mutate in enumerate(mutations):
            with self.subTest(i=i):
                bad = copy.deepcopy(good)
                mutate(bad)
                self.assertInvalid(good, bad, 'right')

    def test_small_error_within_tolerance_but_selection_changes_fails(self):
        below = f32(0.49999997)
        self.assertLess(below, 0.5)
        res = cmp(make_report(self.K3, [1.0, 0.5, 0.5]), make_report(self.K3, [1.0, 0.5, below]), atol=1e-6)
        self.assertTrue(res['flags']['numerical'])
        self.assertFalse(res['flags']['selection'])
        self.assertTrue(res['flags']['rank'])
        self.assertEqual(res['status'], 'fail')
        self.assertEqual(res['selection']['mismatched_dates'], [D1])
        self.assertEqual(res['numeric']['bit_differing_count'], 1)
        self.assertEqual(res['numeric']['value_differing_count'], 1)
        self.assertEqual(res['numeric']['outside_tolerance_count'], 0)

    def test_tie_at_second_selects_more_than_two(self):
        info = replay.per_date(keys(D1, 'ABCD'), [1.0, 0.5, 0.5, 0.25])[0]
        self.assertEqual(info['selected'], ['A', 'B', 'C'])
        self.assertEqual((info['count_selected'], info['ties_at_second']), (3, 2))
        self.assertEqual((info['threshold'], info['second_score'], info['gap_2nd_3rd']), (0.5, 0.5, 0.0))
        self.assertEqual(info['fixed_top2'], ['A', 'B'])

    def test_only_two_stocks_ok(self):
        info = replay.per_date(keys(D1, 'XY'), [0.25, 0.75])[0]
        self.assertEqual((info['selected'], info['gap_2nd_3rd'], info['fixed_top2']), (['X', 'Y'], None, ['Y', 'X']))
        rep = make_report(keys(D1, 'XY'), [0.25, 0.75])
        self.assertEqual(cmp(rep, copy.deepcopy(rep))['status'], 'pass')

    def test_date_with_single_stock_rejected(self):
        rep = make_report(keys(D1, 'AB') + keys(D2, 'A'), [1.0, 0.5, 0.25])
        self.assertInvalid(rep, copy.deepcopy(rep), 'selection')

    def test_fixed_top2_is_secondary_diagnostic(self):
        left, right = make_report(self.K3, [0.5, 0.5, 1.0]), make_report(self.K3, [1.0, 0.5, 0.5])
        res = cmp(left, right, atol=1.0, allow_rank_changes=True)
        self.assertTrue(res['flags']['selection'])
        self.assertFalse(res['flags']['fixed_top2'])
        self.assertEqual(res['status'], 'pass')
        self.assertEqual(cmp(left, right, atol=1.0)['status'], 'fail')  # rank change, default

    def test_rank_change_outside_holdings_flagged(self):
        k4 = keys(D1, 'ABCD')
        left, right = make_report(k4, [1.0, 0.875, 0.5, 0.25]), make_report(k4, [1.0, 0.875, 0.25, 0.5])
        res = cmp(left, right, atol=1.0)
        self.assertTrue(res['flags']['selection'] and res['flags']['numerical'])
        self.assertFalse(res['flags']['rank'])
        self.assertEqual(res['selection']['rank_changed_dates'], [{'date': D1, 'changed_positions': 2}])
        self.assertEqual(res['status'], 'fail')
        self.assertEqual(cmp(left, right, atol=1.0, allow_rank_changes=True)['status'], 'pass')

    def test_signed_zero_bits_differ_but_numeric_pass(self):
        res = cmp(make_report(self.K3, [1.0, 0.0, -1.0]), make_report(self.K3, [1.0, -0.0, -1.0]))
        self.assertFalse(res['flags']['exact_bits'])
        self.assertTrue(res['flags']['numerical'] and res['flags']['selection'] and res['flags']['rank'])
        self.assertEqual((res['status'], res['numeric']['bit_differing_count']), ('pass', 1))

    def test_invalid_tolerances_rejected(self):
        rep = make_report(self.K3, [1.0, 0.5, 0.25])
        for kw in ({'atol': -1.0}, {'atol': float('nan')}, {'rtol': float('inf')}, {'atol': True}, {'rtol': '0'}):
            with self.subTest(kw=kw):
                self.assertInvalid(rep, copy.deepcopy(rep), 'args', **kw)


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def put(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, 'wb') as fh:
            fh.write(data.encode() if isinstance(data, str) else data)
        return path

    def test_compare_cli_exit_codes_and_existing_output(self):
        k = keys(D1, 'ABC')
        left = self.put('l.json', json.dumps(make_report(k, [1.0, 0.5, 0.25])))
        same = self.put('s.json', json.dumps(make_report(k, [1.0, 0.5, 0.25])))
        diff = self.put('d.json', json.dumps(make_report(k, [1.0, 0.25, 0.5])))
        nan = self.put('n.json', json.dumps(make_report(k, [1.0, 0.5, 0.25])).replace('0.25', 'NaN'))
        out = os.path.join(self.tmp, 'o1.json')
        self.assertEqual(run_main(['compare', '--left', left, '--right', same, '--output', out])[0], 0)
        with open(out) as fh:
            self.assertEqual(json.load(fh)['status'], 'pass')
        self.assertEqual(run_main(['compare', '--left', left, '--right', diff, '--output',
                                   os.path.join(self.tmp, 'o2.json')])[0], 1)
        code, msg = run_main(['compare', '--left', left, '--right', nan, '--output', os.path.join(self.tmp, 'o3.json')])
        self.assertEqual((code, msg['status'], msg['phase']), (2, 'invalid', 'right'))
        keep = self.put('keep.json', 'keep')
        code, msg = run_main(['compare', '--left', left, '--right', same, '--output', keep])
        self.assertEqual((code, msg['phase']), (2, 'output'))
        with open(keep) as fh:
            self.assertEqual(fh.read(), 'keep')
        self.assertEqual(run_main(['compare', '--left', left, '--right', same, '--output',
                                   os.path.join(self.tmp, 'o4.json'), '--atol', 'nan'])[0], 2)
        self.assertEqual(run_main(['bogus'])[0], 2)

    def package(self, model_bytes, matrix):
        pkg = {'schema_version': 1, 'baseline_mode': 'legacy_compatibility', 'feature_names': ['f1', 'f2'],
               'gate_features': ['f1', 'f2'], 'matrix_dtype': '<f8', 'preprocessing_id': 'prep-1',
               'nan_policy': 'allow', 'artifacts': {'active_model': hashlib.sha256(model_bytes).hexdigest(),
                                                    'rank_model': 'f' * 64},
               'shape': [2, 2], 'matrix_sha256': hashlib.sha256(matrix).hexdigest(),
               'row_keys': keys(D1, 'AB'), 'extra': 'allowed'}
        return pkg

    def test_package_validation(self):
        pkg = self.package(b'm', b'x')
        self.assertEqual(replay.validate_package(copy.deepcopy(pkg))['extra'], 'allowed')
        mutations = {'bool_shape': ('shape', [True, 2]), 'float_shape': ('shape', [2.0, 2]),
                     'gate_missing_feature': ('gate_features', ['f1']), 'gate_empty': ('gate_features', []),
                     'gate_duplicate': ('gate_features', ['f1', 'f1', 'f2']),
                     'shape_f': ('shape', [2, 3]), 'dup_feat': ('feature_names', ['f1', 'f1']),
                     'nan_policy': ('nan_policy', 'forbid'), 'dtype': ('matrix_dtype', '>f8'),
                     'unsorted': ('row_keys', keys(D1, 'BA')), 'dup_key': ('row_keys', keys(D1, 'AA')),
                     'bad_date': ('row_keys', keys('2024-1-02', 'AB')), 'bool_ver': ('schema_version', True),
                     'mode': ('baseline_mode', 'other'), 'model_hash': ('artifacts', {'active_model': 'xyz'}),
                     'matrix_hash': ('matrix_sha256', 'A' * 64)}
        for name, (field, value) in mutations.items():
            with self.subTest(name=name), self.assertRaises(replay.ReplayError):
                replay.validate_package(dict(copy.deepcopy(pkg), **{field: value}))

    def _pickle_argv(self, out, pkg_path, pkg_hash, matrix, model, flag=True):
        argv = ['pickle', '--package', pkg_path, '--expected-package-sha256', pkg_hash, '--matrix', matrix,
                '--model', model, '--output', out]
        return argv + (['--allow-trusted-model-pickle'] if flag else [])

    def test_pickle_cli_never_loads_on_bad_inputs(self):
        model_bytes = b'trusted-model-placeholder'
        matrix = struct.pack('<4d', 1.0, float('nan'), 2.0, 3.0)
        pkg_bytes = json.dumps(self.package(model_bytes, matrix)).encode()
        pkg_path, pkg_hash = self.put('package.json', pkg_bytes), hashlib.sha256(pkg_bytes).hexdigest()
        mat, model = self.put('m.bin', matrix), self.put('model.pkl', model_bytes)
        cases = {
            'no_flag': ((pkg_path, pkg_hash, mat, model, False), 'args'),
            'pkg_hash': ((pkg_path, 'e' * 64, mat, model, True), 'package'),
            'matrix_hash': ((pkg_path, pkg_hash, self.put('m2.bin', matrix[::-1]), model, True), 'matrix'),
            'matrix_len': ((pkg_path, pkg_hash, self.put('m3.bin', matrix[:-8]), model, True), 'matrix'),
            'model_hash': ((pkg_path, pkg_hash, mat, self.put('o.pkl', b'other'), True), 'model_hash'),
        }
        for name, (args, phase) in cases.items():
            with self.subTest(name=name), mock.patch.object(replay, '_pickle_loads') as loads, \
                    mock.patch.object(replay, '_runtime') as runtime:
                out = os.path.join(self.tmp, 'out_' + name)
                code, msg = run_main(self._pickle_argv(out, *args))
                self.assertEqual((code, msg['status'], msg['phase']), (2, 'error', phase))
                loads.assert_not_called()
                runtime.assert_not_called()
                with open(os.path.join(out, 'report.json')) as fh:
                    self.assertEqual(json.load(fh)['status'], 'error')
        existing = os.path.join(self.tmp, 'existing')
        os.mkdir(existing)
        self.put('existing/marker', 'keep')
        with mock.patch.object(replay, '_pickle_loads') as loads:
            code, msg = run_main(self._pickle_argv(existing, pkg_path, pkg_hash, mat, model))
        self.assertEqual((code, msg['phase']), (2, 'output'))
        loads.assert_not_called()
        self.assertEqual(os.listdir(existing), ['marker'])

    def test_json_cli_rejects_reference_and_model_hash_before_loading(self):
        model_bytes, matrix = b'pickle-bytes', struct.pack('<4d', 1.0, 2.0, 3.0, 4.0)
        pkg = self.package(model_bytes, matrix)
        pkg_bytes = json.dumps(pkg).encode()
        pkg_hash = hashlib.sha256(pkg_bytes).hexdigest()
        hashes = {'package': pkg_hash, 'matrix': pkg['matrix_sha256'],
                  'source_pickle': pkg['artifacts']['active_model'], 'exported_json': 'd' * 64}
        ref_bytes = json.dumps(make_report(keys(D1, 'AB'), [0.5, 0.25], hashes=hashes)).encode()
        paths = [self.put('p.json', pkg_bytes), self.put('m.bin', matrix), self.put('model.json', b'{}'),
                 self.put('ref.json', ref_bytes)]
        ref_hash = hashlib.sha256(ref_bytes).hexdigest()
        for name, rhash, phase in (('ref', 'e' * 64, 'reference'), ('model', ref_hash, 'model_hash')):
            out = os.path.join(self.tmp, 'json_' + name)
            argv = ['json', '--package', paths[0], '--expected-package-sha256', pkg_hash, '--matrix', paths[1],
                    '--model', paths[2], '--reference', paths[3], '--expected-reference-sha256', rhash,
                    '--output', out]
            with self.subTest(name=name), mock.patch.object(replay, '_runtime') as runtime:
                code, msg = run_main(argv)
                self.assertEqual((code, msg['phase']), (2, phase))
                runtime.assert_not_called()


if __name__ == '__main__':
    unittest.main()
