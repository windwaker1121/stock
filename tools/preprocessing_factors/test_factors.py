"""Synthetic unit tests for factors.py (no real data, no real model, no XGBoost calls).

Run (with replay.py / variants.py on PYTHONPATH):
    python3 -m unittest -v test_factors
"""
import argparse
import json
import os
import tempfile
import unittest

import numpy as np

import replay
import variants
import factors as F

FN = [f"f{i:02d}" for i in range(49)]
GF = FN + [f"g{i:02d}" for i in range(40)]
KEYS = [["2024-01-02", "1101"], ["2024-01-02", "2330"], ["2024-01-03", "1101"], ["2024-01-03", "2330"]]
PAYLOAD = 0x7FF8000000000ABC          # non-canonical quiet NaN
ACTIVE, SOURCE = "a" * 64, "b" * 64
FAIL = (variants.VariantError, replay.ReplayError)
POS0, NEG0 = np.float64(0.0).view("<u8"), np.float64(-0.0).view("<u8")


def sha(b):
    return variants.sha256_hex(b)


def mats():
    B = np.full((4, 49), 0.25)
    B.view("<u8")[0, 0] = PAYLOAD
    B[1, 3] = np.nan
    B[2, 5] = -0.0
    T = np.where(np.isnan(B), 0.5, B)
    T[2, 5] = 0.0                     # signed-zero-only change
    T[3, 7] = 0.25 + 2.0 ** -30       # vanishes in float32
    T[3, 8] = 0.25 + 2.0 ** -20       # survives float32
    return B, T


def fake_predict(mat):
    """Deterministic stand-in scorer (sum of row, NaN -> -1); NOT XGBoost."""
    return np.nan_to_num(mat, nan=-1.0).sum(axis=1).astype("<f4").tobytes()


def fixture(B=None, T=None, pkg_keys=None):
    if B is None:
        B, T = mats()
    bp, tp = fake_predict(B), fake_predict(T)
    model = b'{"synthetic": "model json bytes"}'
    pkg = {"schema_version": 1, "baseline_mode": "legacy_compatibility", "feature_names": FN,
           "gate_features": GF, "matrix_dtype": "<f8", "preprocessing_id": "synthetic", "nan_policy": "allow",
           "artifacts": {"active_model": ACTIVE, "feature_cache_parquet": SOURCE}, "shape": [4, 49],
           "matrix_sha256": sha(B.tobytes()), "row_keys": pkg_keys or KEYS}
    pkg_b = variants.dumps_strict(pkg)
    ph, mh = sha(pkg_b), sha(model)
    common = {"inputs": {"source_parquet_sha256": SOURCE, "package_sha256": ph, "reference_sha256": "c" * 64,
                         "model_json_sha256": mh},
              "model": {"model_json_sha256": mh, "source_pickle_sha256": ACTIVE, "model_rounds": 166,
                        "iteration_range": [0, 166], "loader": "synthetic", "pickle_deserialized": False},
              "reference": {"hashes": {"package": ph, "matrix": sha(B.tobytes()), "source_pickle": ACTIVE,
                                       "exported_json": mh},
                            "predictions_sha256": sha(bp), "execution": {"iteration_range": [0, 166]},
                            "baseline_prediction_bytes_match": True},
              "feature_names": FN, "execution": {"iteration_range": [0, 166]}, "runtime": {"python": "synthetic"}}
    info = {"feature_names": FN, "gate_features": GF}

    def rep(name, mat, pb):
        return variants.dumps_strict(variants.make_report(name, KEYS, mat, pb, np.frombuffer(pb, "<f4"), common, info))
    blobs = {"package": pkg_b, "baseline_report": rep(F.BASE_VARIANT, B, bp), "baseline_matrix": B.tobytes(),
             "tanh_report": rep(F.TANH_VARIANT, T, tp), "tanh_matrix": T.tobytes(), "model": model}
    return blobs, {k: sha(v) for k, v in blobs.items()}


def mutated(key, fn):
    blobs, _ = fixture()
    obj = json.loads(blobs[key])
    fn(obj)
    blobs[key] = variants.dumps_strict(obj)
    return blobs, {k: sha(v) for k, v in blobs.items()}


def meta_for(hashes):
    return {"manifest_sha256": "0" * 64, "files": hashes}


class StateConstruction(unittest.TestCase):
    def test_mask_separation_preserves_nan_payload_and_signed_zero(self):
        B, T = mats()
        st, chk = F.build_states(B, T)
        u10, u01 = st["finite_only"].view("<u8"), st["missing_only"].view("<u8")
        self.assertEqual(int(u10[0, 0]), PAYLOAD)                 # baseline NaN payload kept
        self.assertTrue(np.isnan(st["finite_only"][1, 3]))
        self.assertEqual(u10[2, 5], POS0)                         # tanh +0.0 on finite cell
        self.assertEqual(u01[2, 5], NEG0)                         # baseline -0.0 preserved
        self.assertEqual(st["missing_only"][0, 0], 0.5)
        self.assertTrue(np.isfinite(st["missing_only"]).all())
        self.assertEqual(st["finite_only"][3, 8], T[3, 8])
        self.assertEqual(st["missing_only"][3, 8], 0.25)
        self.assertEqual(st["baseline"].tobytes(), B.tobytes())
        self.assertEqual(st["combined"].tobytes(), T.tobytes())
        self.assertEqual((chk["finite_cells"], chk["missing_cells"]), (194, 2))
        self.assertEqual(chk["distinct_baseline_nan_bit_patterns"], 2)

    def test_recomposition_bitwise_and_tamper_detection(self):
        B, T = mats()
        st, chk = F.build_states(B, T)
        self.assertTrue(chk["recompose_combined_bitwise"] and chk["recompose_baseline_bitwise"])
        fin = np.isfinite(B)
        bad = {k: v.copy() for k, v in st.items()}
        bad["finite_only"].view("<u8")[0, 0] = 0x7FF8000000000000  # canonicalized NaN
        with self.assertRaises(F.FactorError):
            F.verify_states(bad, fin)
        bad = {k: v.copy() for k, v in st.items()}
        bad["missing_only"][2, 5] = 0.0                            # -0.0 lost
        with self.assertRaises(F.FactorError):
            F.verify_states(bad, fin)

    def test_inf_rejected(self):
        B, T = mats()
        Bi = B.copy()
        Bi[0, 1] = np.inf
        with self.assertRaises(F.FactorError):
            F.build_states(Bi, T)
        with self.assertRaises(F.FactorError):
            F.decode_matrix(Bi.tobytes(), [4, 49], "m")
        for bad in (np.nan, np.inf, -np.inf):
            Tb = T.copy()
            Tb[1, 1] = bad
            with self.assertRaises(F.FactorError):
                F.build_states(B, Tb)

    def test_shape_dtype_empty_rejected(self):
        B, T = mats()
        cases = [(B.astype(np.float32), T), (B, T[:3]), (B[:0], T[:0]), (B[0], T[0]),
                 (B.astype(">f8"), T), (B, T.tolist())]
        for b, t in cases:
            with self.subTest(b=getattr(b, "shape", None)), self.assertRaises(F.FactorError):
                F.build_states(b, t)
        with self.assertRaises(F.FactorError):
            F.decode_matrix(B.tobytes()[:-8], [4, 49], "m")


class Diagnostics(unittest.TestCase):
    def test_endpoint_equality_does_not_exclude_cancelling_interaction(self):
        keys = [["2024-01-02", "a"], ["2024-01-02", "b"]]
        p = {k: np.array(v, '<f4') for k, v in {
            'baseline': [1, 1], 'finite_only': [2, 1],
            'missing_only': [3, 1], 'combined': [3, 1]}.items()}
        self.assertTrue(np.array_equal(p['combined'], p['missing_only']))
        result = F.interaction(keys, p)
        self.assertEqual(result['changed_rows_by_state']['finite_only'], 1)
        self.assertEqual(result['nonzero_count'], 1)
        self.assertEqual(result['per_row'][0]['interaction'], -1.0)

    def test_cell_diffs_bit_vs_numeric_and_f32(self):
        B, T = mats()
        d = F.cell_diffs(B, T)
        self.assertEqual(d["float64"], {"numeric_diff": 2, "bit_diff": 3, "signed_zero_only": 1,
                                        "max_abs_diff": 2.0 ** -20})
        f32 = d["float32_cast"]
        self.assertEqual((f32["numeric_diff"], f32["bit_diff"], f32["signed_zero_only"]), (1, 2, 1))
        self.assertEqual(f32["f64_numeric_diff_vanished"], 1)
        self.assertEqual(d["nan_transitions"]["nan_to_finite"], 2)
        st, _ = F.build_states(B, T)
        n = F.cell_diffs(B, st["finite_only"])["nan_transitions"]
        self.assertEqual((n["both_nan"], n["both_nan_payload_bit_diff"], n["nan_to_finite"]), (2, 0, 0))

    def test_tiny_finite_change_survives_or_vanishes_in_f32(self):
        a = np.array([[1.0, 1.0]])
        v = np.array([[np.nextafter(1.0, 2.0), 1.0 + 2.0 ** -23]])
        d = F.cell_diffs(a, v)
        self.assertEqual(d["float64"]["numeric_diff"], 2)
        self.assertEqual(d["float32_cast"]["numeric_diff"], 1)        # 2**-23 survives
        self.assertEqual(d["float32_cast"]["f64_numeric_diff_vanished"], 1)

    def test_prediction_signed_zero_is_not_score_movement(self):
        a = np.array([0.0, 1.0, 2.0], "<f4")
        b = np.array([-0.0, 1.0, 2.5], "<f4")
        d = F.pred_diffs(a, b)
        self.assertEqual((d["numeric_diff"], d["bit_diff"], d["signed_zero_only"]), (1, 2, 1))
        self.assertFalse(d["bytes_equal"])

    def test_factorial_interaction_including_interaction_only(self):
        keys = [["2024-01-02", s] for s in ("a", "b", "c", "d", "e")]
        p = {"baseline": [1, 1, 1, 1, 0.0], "finite_only": [2, 1, 1, 1, -0.0],
             "missing_only": [1, 3, 1, 1, 0.0], "combined": [2, 3, 5, 1, 0.0]}
        p = {k: np.array(v, "<f4") for k, v in p.items()}
        r = F.interaction(keys, p)
        self.assertEqual(r["nonzero_count"], 1)
        self.assertEqual(r["max_abs"], 4.0)
        self.assertEqual(r["pure_interaction_rows"], 1)              # row c: only 11 moves
        self.assertEqual(r["additive_changed_rows"], 2)
        self.assertEqual(r["changed_rows_numeric"], 3)
        self.assertEqual(r["bit_only_rows_by_state"]["finite_only"], 1)  # row e: -0.0 only
        self.assertEqual([x["row_key"][1] for x in r["per_row"]], ["a", "b", "c"])
        self.assertEqual(r["per_row"][2]["interaction"], 4.0)
        self.assertEqual(r["per_row"][0]["delta_vs_baseline"], {"finite_only": 1.0, "missing_only": 0.0,
                                                                "combined": 1.0})


class InputValidation(unittest.TestCase):
    def test_fixture_accepted(self):
        ctx = F.parse_inputs(*fixture())
        self.assertEqual(ctx["config_differences"].keys(), F.EXPECTED_CONFIG_DIFF)

    def test_reordered_and_duplicate_keys_rejected(self):
        with self.assertRaises(FAIL):
            F.parse_inputs(*mutated("tanh_report", lambda r: r["row_keys"].reverse()))
        with self.assertRaises(FAIL):
            F.parse_inputs(*fixture(pkg_keys=[KEYS[0], KEYS[0], KEYS[2], KEYS[3]]))
        with self.assertRaises(FAIL):
            F.parse_inputs(*fixture(pkg_keys=[KEYS[1], KEYS[0], KEYS[2], KEYS[3]]))
        with self.assertRaises(FAIL):
            F.parse_inputs(*fixture(pkg_keys=[["2024-02-30", "1"]] + KEYS[1:]))

    def test_malformed_reports_rejected(self):
        cases = {
            "schema": ("tanh_report", lambda r: r.update(schema="other/1")),
            "status": ("tanh_report", lambda r: r.update(status="ok")),
            "mislabel": ("tanh_report", lambda r: r.update(variant="legacy_gate89")),
            "config": ("baseline_report", lambda r: r["variant_config"].update(gate="model_features_49")),
            "model_hash": ("tanh_report", lambda r: r["model"].update(model_json_sha256="d" * 64)),
            "input_model": ("tanh_report", lambda r: r["inputs"].update(model_json_sha256="d" * 64)),
            "pickle_src": ("baseline_report", lambda r: r["model"].update(source_pickle_sha256="d" * 64)),
            "features": ("baseline_report", lambda r: r["feature_names"].reverse()),
            "pred_hash": ("tanh_report", lambda r: r.update(predictions_sha256="e" * 64)),
            "pred_value": ("tanh_report", lambda r: r["predictions"].__setitem__(0, 0.1)),
            "checks": ("tanh_report", lambda r: r["checks"].update(extra=True)),
            "nan_count": ("tanh_report", lambda r: r.update(nan_count=1)),
            "ref_pkg": ("baseline_report", lambda r: r["reference"]["hashes"].update(package="d" * 64)),
            "runtime": ("tanh_report", lambda r: r.update(runtime={"python": "other"})),
            "pkg_model": ("package", lambda p: p["artifacts"].update(active_model="d" * 64)),
        }
        for name, (key, fn) in cases.items():
            with self.subTest(name), self.assertRaises(FAIL):
                F.parse_inputs(*mutated(key, fn))

    def test_hash_and_matrix_mismatch_rejected(self):
        blobs, hashes = fixture()
        with self.assertRaises(FAIL):
            F.parse_inputs(blobs, dict(hashes, model="f" * 64))
        B, T = mats()
        B2 = B.copy()
        B2[0, 1] = 0.3
        with self.assertRaises(FAIL):
            F.parse_inputs(dict(blobs, baseline_matrix=B2.tobytes()), dict(hashes, baseline_matrix=sha(B2.tobytes())))
        T2 = T.copy()
        T2[0, 1] = np.nan
        with self.assertRaises(FAIL):
            F.parse_inputs(dict(blobs, tanh_matrix=T2.tobytes()), dict(hashes, tanh_matrix=sha(T2.tobytes())))

    def test_manifest_strict_and_hash_before_parse(self):
        blobs, hashes = fixture()
        with tempfile.TemporaryDirectory() as d:
            for k, v in blobs.items():
                with open(os.path.join(d, k + ".bin"), "wb") as fh:
                    fh.write(v)
            files = {k: {"path": k + ".bin", "sha256": hashes[k]} for k in F.FILE_KEYS}

            def write(obj_text):
                p = os.path.join(d, "manifest.json")
                with open(p, "wb") as fh:
                    fh.write(obj_text.encode())
                return p, sha(obj_text.encode())
            good = json.dumps({"schema": F.MANIFEST_SCHEMA, "files": files})
            p, h = write(good)
            meta, got = F.load_manifest(p, h)
            self.assertEqual(got, blobs)
            self.assertEqual(meta["files"], hashes)
            with self.assertRaises(FAIL):
                F.load_manifest(p, "0" * 64)                       # hash checked before parse
            bad_texts = [good[:-1] + ', "extra": 1}', good[:-1] + ', "schema": "x"}',
                         json.dumps({"schema": "other/1", "files": files}),
                         json.dumps({"schema": F.MANIFEST_SCHEMA, "files": dict(files, model={"path": "model.bin"})}),
                         json.dumps({"schema": F.MANIFEST_SCHEMA,
                                     "files": dict(files, model={"path": "model.bin", "sha256": "1" * 64})})]
            for text in bad_texts:
                with self.subTest(text=text[-60:]), self.assertRaises(FAIL):
                    F.load_manifest(*write(text))


class ComputeAndOutput(unittest.TestCase):
    def test_endpoint_mismatch_fails_closed_before_hybrids(self):
        ctx = F.parse_inputs(*fixture())
        calls = []

        def pred(mat):
            calls.append(mat.tobytes())
            out = bytearray(fake_predict(mat))
            if mat.tobytes() == ctx["T"].tobytes():
                out[0] ^= 1
            return bytes(out)
        with self.assertRaises(F.FactorError):
            F.compute(ctx, pred)
        self.assertEqual(calls, [ctx["B"].tobytes(), ctx["T"].tobytes()])  # no hybrid scored
        with self.assertRaises(F.FactorError):
            F.compute(ctx, lambda m: fake_predict(m)[:-4])

    def test_end_to_end_outputs_and_overwrite_refusal(self):
        blobs, hashes = fixture()
        ctx = F.parse_inputs(blobs, hashes)
        states, cons, pb = F.compute(ctx, fake_predict)
        reports, summary = F.build_outputs(ctx, meta_for(hashes), states, cons, pb)
        self.assertEqual([reports[s]["state"] for s in F.STATES], list(F.STATES))
        self.assertTrue(all(r["schema"] == F.STATE_SCHEMA and "variant" not in r for r in reports.values()))
        self.assertEqual(reports["baseline"]["predictions_sha256"], sha(fake_predict(ctx["B"])))
        e = summary["endpoint_identity"]
        self.assertEqual(e["combined_vs_missing_only"]["bytes_equal"], pb["combined"] == pb["missing_only"])
        self.assertEqual(e["combined_vs_finite_only"]["bytes_equal"], pb["combined"] == pb["finite_only"])
        self.assertEqual(set(summary["comparisons_vs_baseline"]), set(F.STATES[1:]))
        self.assertIn("score_comparison", summary["comparisons_vs_baseline"]["combined"])
        rblobs = {s: variants.dumps_strict(r) for s, r in reports.items()}
        sblob = variants.dumps_strict(summary)
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            F.write_outputs(out, states, rblobs, sblob)
            with open(os.path.join(out, "finite_only", "matrix.bin"), "rb") as fh:
                self.assertEqual(fh.read(), states["finite_only"].tobytes())
            self.assertTrue(os.path.isfile(os.path.join(out, "summary.json")))
            with self.assertRaises(variants.VariantError):
                F.write_outputs(out, states, rblobs, sblob)
            args = argparse.Namespace(output=out, manifest=os.path.join(d, "none"),
                                      expected_manifest_sha256="0" * 64)
            with self.assertRaises(F.FactorError):
                F.run(args)                                        # refused before reading anything


if __name__ == "__main__":
    unittest.main()
