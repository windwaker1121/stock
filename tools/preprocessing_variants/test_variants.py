"""Synthetic unit tests for variants.py (no real data, no network, no XGBoost needed)."""
import copy
import hashlib
import os
import sys
import tempfile
import unittest
import warnings
from unittest.mock import Mock

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import variants as V  # noqa: E402

D1, D2 = "2024-01-31", "2024-02-29"
FEAT = ["f0", "f1"]
GATE = ["f0", "f1", "g0"]


def make_df(rows):
    """rows: list of (stock_id, date, f0, f1, g0); deliberately unsorted."""
    idx = pd.MultiIndex.from_arrays([[r[0] for r in rows], pd.to_datetime([r[1] for r in rows])],
                                    names=["stock_id", "date"])
    return pd.DataFrame({c: [float(r[i + 2]) for r in rows] for i, c in enumerate(GATE)}, index=idx)


def sample_df():
    inf = float("inf")
    return make_df([("B", D2, 0.5, inf, 1.0), ("A", D2, -inf, 0.25, 1.0),
                    ("C", D1, 800.0, -0.0, np.nan), ("A", D1, 0.1, 0.2, 1.0), ("B", D1, 0.3, 0.0, 1.0)])


def report(**over):
    rep = {"status": "successful", "inputs": {"source_parquet_sha256": "a" * 64, "model_json_sha256": "b" * 64},
           "model": {"model_json_sha256": "b" * 64, "model_rounds": 166}, "reference": {"x": 1},
           "feature_names": FEAT, "execution": {"nthread": 1}, "runtime": {"xgboost": "2.1.4"},
           "variant_config": {"name": "legacy_gate89", "fill_nan_value": None}}
    rep.update(over)
    return rep


class KeyAndScoreTests(unittest.TestCase):
    def test_alignment_by_key_not_position(self):
        bk = [[D1, "A"], [D1, "B"], [D1, "C"]]
        vk = list(reversed(bk))
        res = V.compare_scores(bk, [3.0, 2.0, 1.0], vk, [1.0, 2.0, 3.0])
        self.assertFalse(np.array_equal([3.0, 2.0, 1.0], [1.0, 2.0, 3.0]))  # positional would differ
        c = res["per_date"][0]["common"]
        self.assertEqual((c["bitwise_diff_count"], c["rank_changed_count"]), (0, 0))
        swapped = V.compare_scores(bk, [3.0, 2.0, 1.0], vk, [1.0, 3.0, 2.0])["per_date"][0]["common"]
        self.assertEqual((swapped["bitwise_diff_count"], swapped["rank_changed_count"]), (2, 2))

    def test_extra_candidate_wins_full_selection_only(self):
        bk = [[D1, "A"], [D1, "B"], [D1, "C"]]
        res = V.compare_scores(bk, [3.0, 2.0, 1.0], bk + [[D1, "D"]], [3.0, 2.0, 1.0, 9.0])
        e = res["per_date"][0]
        self.assertEqual(e["common"]["bitwise_diff_count"], 0)
        self.assertEqual(e["common"]["rank_changed_count"], 0)
        self.assertFalse(e["common"]["selection_changed"])
        self.assertEqual(e["full"]["variant_selected"], ["A", "D"])
        self.assertEqual(e["full"]["added_rows_selected"], ["D"])
        self.assertEqual(e["full"]["selection_removed"], ["B"])
        self.assertEqual(e["change_kind"], "coverage_only")
        self.assertEqual(e["full_selection_change_source"], "coverage_only")
        a = res["aggregate"]
        self.assertEqual((a["dates_common_selection_changed"], a["dates_full_selection_changed"]), (0, 1))
        self.assertEqual(a["months_full_selection_changed"], 1)

    def test_ties_more_than_two_all_selected(self):
        k = [[D1, s] for s in "ABCD"]
        e = V.compare_scores(k, [5, 5, 5, 1], k, [5, 5, 5, 1])["per_date"][0]["common"]
        self.assertEqual(e["baseline_selected"], ["A", "B", "C"])
        self.assertEqual(e["baseline_second_third_gap"], 0.0)
        e = V.compare_scores(k, [5, 4, 4, 3], k, [5, 4, 4, 3])["per_date"][0]["common"]
        self.assertEqual(e["baseline_selected_count"], 3)
        e2 = V.compare_scores(k[:2], [2, 1], k[:2], [2, 1])["per_date"][0]["common"]
        self.assertIsNone(e2["baseline_second_third_gap"])

    def test_requires_two_stocks_per_date(self):
        with self.assertRaises(V.VariantError):
            V.compare_scores([[D1, "A"]], [1.0], [[D1, "A"]], [1.0])

    def test_removed_rows_not_treated_as_zero(self):
        bk = [[D1, "A"], [D1, "B"], [D1, "C"]]
        e = V.compare_scores(bk, [3.0, 2.0, 1.0], bk[:2], [3.0, 2.0])["per_date"][0]
        self.assertEqual(e["removed_keys"], ["C"])
        self.assertEqual(e["common"]["max_abs_diff"], 0.0)
        self.assertEqual(e["common"]["numeric_diff_count"], 0)

    def test_duplicate_and_invalid_keys_rejected(self):
        for bad in ([[D1, "A"], [D1, "A"]], [["2024-13-01", "A"], [D1, "B"]], [[D1, ""], [D1, "B"]],
                    [[D1, "A", 1], [D1, "B"]], [["20240131", "A"], [D1, "B"]], [[D1, 7], [D1, "B"]]):
            with self.assertRaises(V.VariantError, msg=repr(bad)):
                V.compare_scores(bad, [1.0, 2.0], [[D1, "A"], [D1, "B"]], [1.0, 2.0])

    def test_nonfinite_or_non_f32_scores_rejected(self):
        k = [[D1, "A"], [D1, "B"]]
        for bad in ([np.nan, 1.0], [np.inf, 1.0], [0.1, 1.0]):
            with self.assertRaises(V.VariantError):
                V.compare_scores(k, [1.0, 2.0], k, bad)

    def test_signed_zero_score_bitwise_only(self):
        k = [[D1, "A"], [D1, "B"]]
        c = V.compare_scores(k, [0.0, 1.0], k, [-0.0, 1.0])["per_date"][0]["common"]
        self.assertEqual((c["numeric_diff_count"], c["bitwise_diff_count"]), (0, 1))


class IdentityTests(unittest.TestCase):
    def test_config_diff_reported(self):
        diff = V.check_comparable(report(), report(variant_config={"name": "fill_gate89", "fill_nan_value": -1.1}))
        self.assertEqual(diff["fill_nan_value"], {"baseline": None, "variant": -1.1})

    def test_identity_mismatches_rejected(self):
        muts = [{"model": {"model_json_sha256": "c" * 64, "model_rounds": 166}},
                {"inputs": {"source_parquet_sha256": "d" * 64, "model_json_sha256": "b" * 64}},
                {"feature_names": ["f1", "f0"]}, {"runtime": {"xgboost": "3.0"}}, {"status": "failed"}]
        for m in muts:
            with self.assertRaises(V.VariantError, msg=repr(m)):
                V.check_comparable(report(), report(**m))
        bad = report()
        del bad["execution"]
        with self.assertRaises(V.VariantError):
            V.check_comparable(report(), bad)


class MatrixTests(unittest.TestCase):
    def test_nan_transitions_by_key(self):
        bk = [[D1, "A"], [D1, "B"]]
        base = np.array([[np.nan, 1.0], [np.nan, 2.0]])
        var = np.array([[0.5, np.nextafter(2.0, 3.0)], [np.nan, 1.0]])  # rows reversed: B, A
        r = V.compare_matrices(bk, base, [[D1, "B"], [D1, "A"]], var, FEAT)
        self.assertEqual((r["both_nan"], r["nan_to_finite"], r["finite_to_nan"]), (1, 1, 0))
        self.assertEqual(r["finite_bit_diff"], 1)
        self.assertEqual(r["rows_bytes_identical"], 1)
        self.assertEqual(r["per_feature"]["f0"], {"changed_cells": 1, "nan_to_finite": 1, "finite_to_nan": 0})
        self.assertEqual(r["per_feature"]["f1"]["changed_cells"], 1)
        self.assertGreater(r["max_finite_abs_diff"], 0.0)

    def test_signed_zero_bit_difference(self):
        r = V.compare_matrices([[D1, "A"]], np.array([[0.0, np.nan]]), [[D1, "A"]], np.array([[-0.0, np.nan]]), FEAT)
        self.assertEqual((r["finite_bit_diff"], r["signed_zero_bit_diff"]), (1, 1))
        self.assertEqual(r["max_finite_abs_diff"], 0.0)
        self.assertEqual(r["both_nan"], 1)

    def test_inf_rejected(self):
        with self.assertRaises(V.VariantError):
            V.compare_matrices([[D1, "A"]], np.array([[0.0, 1.0]]), [[D1, "A"]], np.array([[np.inf, 1.0]]), FEAT)


class TransformTests(unittest.TestCase):
    def test_legacy_transform_inf_to_nan_without_warnings(self):
        before = np.geterr()
        x = np.array([0.5, np.inf, -np.inf, 800.0, 0.0])
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            y = V.legacy_exp_ratio(x)
        self.assertEqual(np.geterr(), before)
        self.assertTrue(np.isnan(y[1:4]).all())
        self.assertAlmostEqual(y[0], np.tanh(0.5), places=15)
        self.assertEqual(y[4], 0.0)

    def test_build_sorts_gates_and_tanh(self):
        df = sample_df()
        V.validate_source(df, GATE)
        keys, m = V.build_variant(df, "legacy_gate89", FEAT, GATE)
        self.assertEqual(keys, [[D1, "A"], [D1, "B"], [D2, "A"], [D2, "B"]])  # C dropped by g0 gate
        self.assertTrue(m.flags["C_CONTIGUOUS"] and m.dtype == np.dtype("<f8"))
        self.assertEqual(int(np.isnan(m).sum()), 2)  # -inf (A,D2,f0) and +inf (B,D2,f1)
        tk, tm = V.build_variant(df, "tanh_gate89", FEAT, GATE)
        self.assertEqual(tk, keys)
        self.assertEqual(tm[2, 0], -1.0)
        diag = V.compare_matrices(keys, m, tk, tm, FEAT)
        self.assertEqual((diag["nan_to_finite"], diag["finite_to_nan"]), (2, 0))
        self.assertEqual(diag["per_feature"]["f0"]["nan_to_finite"], 1)

    def test_fill_only_replaces_nan(self):
        df = sample_df()
        bk, bm = V.build_variant(df, "legacy_gate89", FEAT, GATE)
        fk, fm = V.build_variant(df, "fill_gate89", FEAT, GATE)
        V.check_variant_requirements("fill_gate89", bk, bm, None, fk, fm, None)
        self.assertEqual(fm[2, 0], -1.1)
        tampered = fm.copy()
        tampered[0, 0] = np.nextafter(tampered[0, 0], 1.0)
        with self.assertRaises(V.VariantError):
            V.check_fill(bm, tampered)

    def test_gate49_superset_identical_common_rows(self):
        df = sample_df()
        bk, bm = V.build_variant(df, "legacy_gate89", FEAT, GATE)
        gk, gm = V.build_variant(df, "legacy_gate49", FEAT, GATE)
        self.assertIn([D1, "C"], gk)
        pos = {tuple(k): i for i, k in enumerate(gk)}
        gp = np.arange(len(gk), dtype="<f4")
        bp = gp[[pos[tuple(k)] for k in bk]]
        V.check_gate49(bk, bm, bp, gk, gm, gp)
        diag = V.compare_matrices(bk, bm, gk, gm, FEAT)
        self.assertEqual((diag["removed_rows"], diag["added_rows"], diag["rows_bytes_identical"]), (0, 1, 4))
        bad = gp.copy()
        bad[pos[(D2, "A")]] += 0.5
        with self.assertRaises(V.VariantError):
            V.check_gate49(bk, bm, bp, gk, gm, bad)
        with self.assertRaises(V.VariantError):  # tanh/fill must keep identical keys
            V.check_variant_requirements("tanh_gate89", bk, bm, bp, gk, gm, gp)


class SourceAndIoTests(unittest.TestCase):
    def test_source_rejections(self):
        good = sample_df()
        dup_idx = pd.concat([good, good.iloc[:1]])
        dup_col = good.copy()
        dup_col.columns = ["f0", "f0", "g0"]
        nonmid = good.copy()
        nonmid.index = pd.MultiIndex.from_arrays(
            [nonmid.index.get_level_values(0), nonmid.index.get_level_values(1) + pd.Timedelta(hours=1)],
            names=["stock_id", "date"])
        empty_sid = make_df([("", D1, 1, 1, 1), ("A", D1, 1, 1, 1)])
        f32 = good.astype({"f1": "float32"})
        renamed = good.rename_axis(["sid", "date"])
        for bad in (dup_idx, dup_col, nonmid, empty_sid, f32, renamed, good.drop(columns=["g0"])):
            with self.assertRaises(V.VariantError):
                V.validate_source(bad, GATE)

    def test_baseline_mismatch_fails_closed(self):
        keys, m = V.build_variant(sample_df(), "legacy_gate89", FEAT, GATE)
        sha = hashlib.sha256(m.tobytes()).hexdigest()
        info = {"row_keys": keys, "shape": [4, 2], "matrix_sha256": sha}
        V.verify_baseline(keys, m, info, sha)
        for bad in ({**info, "matrix_sha256": "0" * 64}, {**info, "row_keys": keys[::-1]}, {**info, "shape": [4, 3]}):
            with self.assertRaises(V.VariantError):
                V.verify_baseline(keys, m, bad, sha)
        with self.assertRaises(V.VariantError):
            V.verify_baseline(keys, m, info, "1" * 64)

    def test_hash_checked_before_parse_and_strict_json(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "x.json")
            with open(p, "wb") as fh:
                fh.write(b"{not json")
            with self.assertRaisesRegex(V.VariantError, "sha256 mismatch"):
                V.read_verified(p, "0" * 64)
        for bad in (b'{"a": NaN}', b'{"a": 1e999}', b'{"a": 1, "a": 2}', b"\xff"):
            with self.assertRaises(V.VariantError):
                V.loads_strict(bad)
        with self.assertRaises(ValueError):
            V.dumps_strict({"a": float("nan")})

    def test_overwrite_refused(self):
        with tempfile.TemporaryDirectory() as td:
            partial = os.path.join(td, "old")
            os.mkdir(partial)
            with open(os.path.join(partial, "summary.json"), "w") as fh:
                fh.write("{}")
            with self.assertRaises(V.VariantError):
                V.create_output_dir(partial)
            new = V.create_output_dir(os.path.join(td, "new"))
            V.write_new(os.path.join(new, "f"), b"1")
            with self.assertRaises(V.VariantError):
                V.write_new(os.path.join(new, "f"), b"2")


class PackageReferenceTests(unittest.TestCase):
    def setUp(self):
        feats = [f"f{i}" for i in range(49)]
        gates = feats + [f"g{i}" for i in range(40)]
        self.keys = [[D1, "A"], [D1, "B"], [D2, "A"]]
        self.pkg = {"schema_version": 1, "baseline_mode": "legacy_compatibility",
            "preprocessing_id": "synthetic-exp-ratio",
            "feature_names": feats, "gate_features": gates, "shape": [3, 49], "matrix_sha256": "1" * 64,
            "matrix_dtype": "<f8", "nan_policy": "allow", "row_keys": self.keys,
            "artifacts": {"feature_cache_parquet": "2" * 64, "active_model": "3" * 64}}
        self.info = V.parse_package(self.pkg)
        preds = [0.5, -0.25, 1.0]
        self.ref = {"schema": "real-model-replay/1", "status": "ok", "mode": "pickle", "prediction_dtype": "<f4",
                    "hashes": {"package": "4" * 64, "matrix": "1" * 64, "source_pickle": "3" * 64,
                               "exported_json": "5" * 64},
                    "feature_names": feats, "row_keys": self.keys, "shape": [3, 49], "predictions": preds,
                    "predictions_sha256": hashlib.sha256(np.asarray(preds, "<f4").tobytes()).hexdigest(),
                    "execution": {"iteration_range": [0, 166]},
                    "checks": {"repeat": True, "booster": True, "json_roundtrip": True}}

    def test_package_validation(self):
        self.assertEqual(self.info["source_sha256"], "2" * 64)
        for path, val in ((("row_keys",), self.keys[::-1]), (("shape",), [3, 48]), (("nan_policy",), "forbid"),
                          (("feature_names",), ["f0"] * 49), (("matrix_dtype",), ">f8")):
            pkg = copy.deepcopy(self.pkg)
            pkg[path[0]] = val
            with self.assertRaises(V.VariantError, msg=path):
                V.parse_package(pkg)

    def test_existing_contract_rejects_wrong_schema_and_gate_membership(self):
        for field, value in [('schema_version', 2), ('baseline_mode', 'candidate'),
                             ('gate_features', self.pkg['gate_features'][1:] + ['unused'])]:
            bad = copy.deepcopy(self.pkg)
            bad[field] = value
            with self.assertRaises(V.VariantError):
                V.parse_package(bad)

    def test_reference_requires_actual_replay_schema_and_status(self):
        V.parse_reference(self.ref, self.info, '4' * 64)
        for field, value in [('status', 'successful'), ('schema', 'other/1'),
                             ('prediction_dtype', '<f8')]:
            bad = copy.deepcopy(self.ref)
            bad[field] = value
            with self.assertRaises(V.VariantError):
                V.parse_reference(bad, self.info, '4' * 64)

    def test_prepared_iteration_range_checked_explicitly(self):
        model = Mock()
        model.get_booster.return_value.num_boosted_rounds.return_value = 166
        xgb, replay = Mock(), Mock()
        xgb.XGBRegressor.return_value = model
        replay.prepare.return_value = ({}, {'iteration_range': [0, 165]})
        with self.assertRaisesRegex(V.VariantError, 'iteration_range'):
            V.load_model(b'{}', self.pkg, replay, xgb)
        replay.prepare.return_value = ({}, {'iteration_range': [0, 166]})
        V.load_model(b'{}', self.pkg, replay, xgb)

    def test_reference_validation(self):
        r = V.parse_reference(self.ref, self.info, "4" * 64)
        self.assertEqual(len(r["prediction_bytes"]), 12)
        with self.assertRaises(V.VariantError):
            V.parse_reference(self.ref, self.info, "6" * 64)
        muts = [("predictions", [0.1, -0.25, 1.0]), ("checks", {"repeat": True, "booster": False, "json_roundtrip": True}),
                ("execution", {"iteration_range": [0, 165]}), ("mode", "json"), ("status", "failed"),
                ("row_keys", self.keys[:2]), ("predictions_sha256", "7" * 64)]
        for k, v in muts:
            ref = copy.deepcopy(self.ref)
            ref[k] = v
            with self.assertRaises(V.VariantError, msg=k):
                V.parse_reference(ref, self.info, "4" * 64)
        ref = copy.deepcopy(self.ref)
        ref["hashes"]["source_pickle"] = "8" * 64
        with self.assertRaises(V.VariantError):
            V.parse_reference(ref, self.info, "4" * 64)


if __name__ == "__main__":
    unittest.main()
