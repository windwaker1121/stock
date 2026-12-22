"""Unit tests for monthly.py (run inside the fixed container; see README.md).

The model is never trained or loaded: variants.load_model / variants.predict are
mocked, while the real variants/replay validation, build_variant, verify_baseline,
parquet decoding and ranking code run on synthetic inputs.
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import monthly  # noqa: E402
import replay  # noqa: E402
import variants  # noqa: E402

FEATS = [f"f{i:02d}" for i in range(49)]
GATE = FEATS + [f"g{i:02d}" for i in range(49, 89)]
GATE_ONLY_COL = "g60"
ORIG_LOADS = variants.loads_strict
DEFAULT_SPEC = [
    ("2020-01-31", "A", True), ("2020-01-31", "B", True), ("2020-01-31", "C", True),
    ("2020-01-31", "D", True), ("2020-01-31", "E", False),
    ("2020-02-28", "A", True), ("2020-02-28", "B", True), ("2020-02-28", "C", True),
    ("2020-03-31", "A", False), ("2020-03-31", "B", False),
    ("2020-04-30", "A", True), ("2020-04-30", "B", True),
]


def sha(b):
    return hashlib.sha256(b).hexdigest()


def make_frame(spec, extra_cols=True):
    rows, sids, dates = [], [], []
    for d, s, eligible in spec:
        base = sum(map(ord, d + s))
        vals = [((base * (j + 3)) % 17 - 8) / 16.0 for j in range(len(GATE))]
        if not eligible:
            vals[GATE.index(GATE_ONLY_COL)] = float("nan")
        if extra_cols:
            vals.append(float("nan"))  # non-gate column: never affects eligibility
        rows.append(vals)
        sids.append(s)
        dates.append(d)
    cols = GATE + (["x_extra"] if extra_cols else [])
    idx = pd.MultiIndex.from_arrays([sids, pd.to_datetime(dates)], names=["stock_id", "date"])
    return pd.DataFrame(np.asarray(rows, dtype=np.float64), columns=cols, index=idx)


def default_scores(keys):
    # exact float32 values (k/8), deterministic per key so row order never matters
    return np.asarray([(sum(map(ord, d + s)) * 37 % 11) / 8.0 for d, s in keys], dtype=np.float32)


def runtime_ok(**over):
    rt = dict(monthly.EXPECTED_CONTRACT["runtime"])
    rt["platform"] = "test-platform"
    rt["env"] = {k: "1" for k in monthly.THREAD_ENV}
    rt.update(over)
    return rt


FAKE_EXEC = {
    "prepare_info": {"booster": "gbtree", "num_features": 49, "num_boosted_rounds": 166, "best_iteration": 165,
                     "booster_attributes": {}},
    "prepare_execution": {"n_jobs": 1, "dmatrix_nthread": 1, "booster_params": {"nthread": 1, "device": "cpu"},
                          "iteration_range": [0, 166], "missing": "nan",
                          "effective_cpu_controls": {"wrapper_n_jobs": 1, "generic_param": None,
                                                     "gbtree_train_param": None}},
    "iteration_range": [0, 166], "model_rounds": 166}


class Bundle:
    pass


def build_bundle(root, spec=DEFAULT_SPEC, contract=None, pkg_mut=None, ref_mut=None, manifest_mut=None):
    os.makedirs(root)
    df = make_frame(spec)
    buf = io.BytesIO()
    df.to_parquet(buf)
    src = buf.getvalue()
    keys, mat = variants.build_variant(df, variants.BASELINE, FEATS, GATE)
    model = b'{"fake": "exported xgboost json model bytes"}'
    pkl_sha = sha(b"original pickle bytes (never loaded)")
    pkg = {"schema_version": 1, "baseline_mode": "legacy_compatibility", "feature_names": FEATS,
           "gate_features": GATE, "matrix_dtype": "<f8", "preprocessing_id": monthly.PREPROCESSING_ID,
           "nan_policy": "allow", "artifacts": {"active_model": pkl_sha, "feature_cache_parquet": sha(src)},
           "shape": [len(keys), 49], "matrix_sha256": sha(mat.tobytes()), "row_keys": keys}
    if pkg_mut:
        pkg_mut(pkg)
    pkg_b = json.dumps(pkg).encode()
    scores = default_scores(keys)
    pred_b = scores.astype("<f4").tobytes()
    ref = {"schema": replay.SCHEMA, "status": "ok", "mode": "pickle",
           "hashes": {"package": sha(pkg_b), "matrix": pkg["matrix_sha256"], "source_pickle": pkl_sha,
                      "exported_json": sha(model)},
           "runtime": {"python": "3.9.0"}, "execution": {"iteration_range": [0, 166]},
           "feature_names": FEATS, "row_keys": keys, "shape": pkg["shape"], "prediction_dtype": "<f4",
           "predictions": [float(x) for x in scores], "predictions_sha256": sha(pred_b),
           "checks": {"repeat": True, "booster": True, "json_roundtrip": True}}
    if ref_mut:
        ref_mut(ref)
    blobs = {"contract.json": json.dumps(contract if contract is not None else monthly.EXPECTED_CONTRACT).encode(),
             "package.json": pkg_b, "reference.json": json.dumps(ref).encode(), "model.json": model,
             "source.parquet": src}
    for name, data in blobs.items():
        with open(os.path.join(root, name), "wb") as fh:
            fh.write(data)
    manifest = {"schema": monthly.MANIFEST_SCHEMA,
                "files": {r: {"path": monthly.BASENAMES[r], "sha256": sha(blobs[monthly.BASENAMES[r]])}
                          for r in monthly.ROLES}}
    if manifest_mut:
        manifest_mut(manifest)
    b = Bundle()
    b.dir, b.blobs, b.model, b.pred_bytes, b.keys, b.df = root, blobs, model, pred_b, keys, df
    b.manifest_path = os.path.join(root, "manifest.json")
    write_manifest(b, json.dumps(manifest).encode())
    return b


def write_manifest(b, data):
    if os.path.exists(b.manifest_path):
        os.unlink(b.manifest_path)
    with open(b.manifest_path, "wb") as fh:
        fh.write(data)
    b.manifest_sha = sha(data)


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="monthly-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bundle(self, name="bundle", **kw):
        return build_bundle(os.path.join(self.tmp, name), **kw)

    def run_tool(self, b, out=None, runtime=None, pred_bytes=None, expected_sha=None, extra=(), execution=None):
        out = out or os.path.join(self.tmp, "out")
        self.calls = []
        self.loads = mock.Mock(side_effect=ORIG_LOADS)

        def fake_load(model_bytes, pkg, rp, xgb):
            self.calls.append("load_model")
            self.assertEqual(model_bytes, b.model)
            self.assertIs(rp, replay)
            return object(), copy.deepcopy(execution if execution is not None else FAKE_EXEC)

        def fake_predict(model, matrix, fn, rp, xgb):
            self.calls.append("predict")
            data = pred_bytes if pred_bytes is not None else b.pred_bytes
            return data, np.frombuffer(data, dtype="<f4")

        def fake_runtime():
            self.calls.append("runtime")
            return runtime if runtime is not None else runtime_ok()

        orig_decode = monthly._decode_parquet

        def decode(data):
            self.calls.append("decode")
            return orig_decode(data)

        orig_build, orig_verify = variants.build_variant, variants.verify_baseline

        def build(*a, **k):
            self.calls.append("build_variant")
            return orig_build(*a, **k)

        def verify(*a, **k):
            self.calls.append("verify_baseline")
            return orig_verify(*a, **k)

        err = io.StringIO()
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(variants, "loads_strict", self.loads))
            st.enter_context(mock.patch.object(variants, "load_model", fake_load))
            st.enter_context(mock.patch.object(variants, "predict", fake_predict))
            st.enter_context(mock.patch.object(variants, "build_variant", build))
            st.enter_context(mock.patch.object(variants, "verify_baseline", verify))
            st.enter_context(mock.patch.object(monthly, "_runtime_versions", fake_runtime))
            st.enter_context(mock.patch.object(monthly, "_decode_parquet", decode))
            st.enter_context(mock.patch.object(monthly, "_import_xgb", lambda: "xgb-sentinel"))
            for p in extra:
                st.enter_context(p)
            st.enter_context(contextlib.redirect_stderr(err))
            st.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = monthly.main(["--manifest", b.manifest_path, "--expected-manifest-sha256",
                                 expected_sha or b.manifest_sha, "--output", out])
        self.stderr = err.getvalue()
        return code, out

    def assertFailNoOutput(self, code, out):
        self.assertEqual(code, 2, self.stderr)
        self.assertFalse(os.path.lexists(out), "no output may be created on failure")


# ---------------------------------------------------------------- end to end (mocked model)
class PipelineTests(Harness):
    def test_success_outputs_and_order(self):
        b = self.bundle()
        code, out = self.run_tool(b)
        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(sorted(os.listdir(out)), sorted(monthly.OUTPUT_FILES + (monthly.SUMMARY_NAME,)))
        self.assertEqual(self.calls, ["runtime", "decode", "build_variant", "verify_baseline", "load_model", "predict"])
        with open(os.path.join(out, "summary.json"), "rb") as fh:
            sbytes = fh.read()
        summary = json.loads(sbytes)
        self.assertEqual(summary["status"], "successful")
        for name in monthly.OUTPUT_FILES:
            with open(os.path.join(out, name), "rb") as fh:
                self.assertEqual(summary["outputs"][name], sha(fh.read()))
        lim = summary["limitations"]
        self.assertIs(lim["pit_verified"], False)
        self.assertIs(lim["training_provenance_complete"], False)
        self.assertIs(lim["execution_backtest_performed"], False)
        self.assertEqual(summary["inputs"]["manifest_sha256"], b.manifest_sha)
        self.assertEqual(summary["contract"], monthly.EXPECTED_CONTRACT)
        self.assertEqual(set(summary["tool_code_sha256"]), {"monthly.py", "variants.py", "replay.py"})
        self.assertNotIn(self.tmp.encode(), sbytes, "absolute paths must not appear in summary")
        with open(os.path.join(out, "predictions.bin"), "rb") as fh:
            self.assertEqual(fh.read(), b.pred_bytes)
        with open(os.path.join(out, "signals.json")) as fh:
            sig = json.load(fh)
        st = {m["legacy_label_date"]: m for m in sig["months"]}
        self.assertEqual(list(st), ["2020-01-31", "2020-02-28", "2020-03-31", "2020-04-30"])
        self.assertEqual(st["2020-03-31"]["status"], "no_signal_gate_empty")
        self.assertEqual(st["2020-03-31"]["ranked"], [])
        self.assertIsNone(st["2020-03-31"]["threshold"])
        self.assertIsNone(st["2020-04-30"]["second_third_gap"])
        self.assertEqual(st["2020-01-31"]["eligible_rows"], 4)
        for m in sig["months"]:
            self.assertNotIn("decision_at", m)
            self.assertNotIn("execution_date", m)
        with open(os.path.join(out, "coverage.json")) as fh:
            cov = json.load(fh)
        mar = [e for e in cov["dates"] if e["legacy_label_date"] == "2020-03-31"][0]
        self.assertEqual((mar["raw_rows"], mar["eligible_rows"], mar["excluded_rows"]), (2, 0, 2))
        jan = cov["dates"][0]
        self.assertEqual((jan["raw_rows"], jan["eligible_rows"], jan["excluded_rows"]), (5, 4, 1))
        self.assertEqual(jan["missing_by_gate_column"][GATE_ONLY_COL], 1)

    def test_deterministic_repeat(self):
        b = self.bundle()
        c1, o1 = self.run_tool(b, out=os.path.join(self.tmp, "o1"))
        c2, o2 = self.run_tool(b, out=os.path.join(self.tmp, "o2"))
        self.assertEqual((c1, c2), (0, 0))
        for name in monthly.OUTPUT_FILES + (monthly.SUMMARY_NAME,):
            with open(os.path.join(o1, name), "rb") as f1, open(os.path.join(o2, name), "rb") as f2:
                self.assertEqual(f1.read(), f2.read(), name)

    def test_source_row_order_invariance(self):
        b1 = self.bundle("b1")
        b2 = self.bundle("b2", spec=list(reversed(DEFAULT_SPEC)))
        self.assertNotEqual(b1.blobs["source.parquet"], b2.blobs["source.parquet"])
        c1, o1 = self.run_tool(b1, out=os.path.join(self.tmp, "o1"))
        c2, o2 = self.run_tool(b2, out=os.path.join(self.tmp, "o2"))
        self.assertEqual((c1, c2), (0, 0), self.stderr)
        for name in monthly.OUTPUT_FILES:
            with open(os.path.join(o1, name), "rb") as f1, open(os.path.join(o2, name), "rb") as f2:
                self.assertEqual(f1.read(), f2.read(), name)

    def test_manifest_hash_checked_before_parse(self):
        b = self.bundle()
        code, out = self.run_tool(b, expected_sha="0" * 64)
        self.assertFailNoOutput(code, out)
        self.loads.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_manifest_tamper_detected(self):
        b = self.bundle()
        good = b.manifest_sha
        write_manifest(b, Path(b.manifest_path).read_bytes() + b" ")
        code, out = self.run_tool(b, expected_sha=good)
        self.assertFailNoOutput(code, out)
        self.loads.assert_not_called()

    def test_bad_expected_hash_format(self):
        b = self.bundle()
        code, out = self.run_tool(b, expected_sha=b.manifest_sha.upper())
        self.assertFailNoOutput(code, out)
        self.loads.assert_not_called()

    def _tamper(self, b, name):
        with open(os.path.join(b.dir, name), "ab") as fh:
            fh.write(b"\x00")

    def test_input_hash_mismatch_before_any_parse(self):
        for name in ("source.parquet", "model.json", "contract.json", "reference.json"):
            with self.subTest(name=name):
                b = self.bundle(f"b-{name}")
                self._tamper(b, name)
                with mock.patch.object(variants, "parse_package", side_effect=AssertionError("parsed")):
                    code, out = self.run_tool(b, out=os.path.join(self.tmp, f"o-{name}"))
                self.assertFailNoOutput(code, out)
                self.assertIn("sha256 mismatch", self.stderr)
                self.assertEqual(self.loads.call_count, 1)  # the manifest only
                self.assertEqual(self.calls, [])  # no runtime/decode/model

    def test_symlinked_input_rejected(self):
        b = self.bundle()
        real = os.path.join(self.tmp, "real_model.json")
        os.rename(os.path.join(b.dir, "model.json"), real)
        os.symlink(real, os.path.join(b.dir, "model.json"))
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)
        self.assertEqual(self.calls, [])

    def test_manifest_schema_exact(self):
        cases = {
            "extra_top": lambda m: m.update(extra=1),
            "schema": lambda m: m.update(schema="monthly-offline-input/2"),
            "traversal": lambda m: m["files"]["model"].update(path="../model.json"),
            "dot_path": lambda m: m["files"]["model"].update(path="./model.json"),
            "abs_path": lambda m: m["files"]["source"].update(path="/inputs/source.parquet"),
            "swapped": lambda m: m["files"]["model"].update(path="package.json"),
            "upper_hash": lambda m: m["files"]["model"].update(sha256=m["files"]["model"]["sha256"].upper()),
            "extra_field": lambda m: m["files"]["model"].update(size=1),
            "missing_role": lambda m: m["files"].pop("contract"),
            "extra_role": lambda m: m["files"].update(env={"path": ".env", "sha256": "0" * 64}),
        }
        for label, mut in cases.items():
            with self.subTest(case=label):
                b = self.bundle(f"b-{label}", manifest_mut=mut)
                code, out = self.run_tool(b, out=os.path.join(self.tmp, f"o-{label}"))
                self.assertFailNoOutput(code, out)
                self.assertEqual(self.calls, [])

    def test_manifest_duplicate_key_rejected(self):
        b = self.bundle()
        text = Path(b.manifest_path).read_text().replace('{"schema"', '{"schema": "x", "schema"', 1)
        write_manifest(b, text.encode())
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)

    def test_pit_modes_fail_before_model_and_output(self):
        for mode in ("market", "system"):
            with self.subTest(mode=mode):
                c = dict(monthly.EXPECTED_CONTRACT, temporal_mode=mode)
                b = self.bundle(f"b-{mode}", contract=c)
                code, out = self.run_tool(b, out=os.path.join(self.tmp, f"o-{mode}"))
                self.assertFailNoOutput(code, out)
                self.assertIn("unavailable_feature_lineage", self.stderr)
                self.assertIn("per-feature historical revision availability", self.stderr)
                self.assertEqual(self.calls, [])

    def test_contract_exact(self):
        cases = {
            "approx_mode": dict(monthly.EXPECTED_CONTRACT, temporal_mode="legacy_replay_approx"),
            "unknown_mode": dict(monthly.EXPECTED_CONTRACT, temporal_mode="asof"),
            "bool_range": dict(monthly.EXPECTED_CONTRACT, iteration_range=[False, 166]),
            "float_rounds": dict(monthly.EXPECTED_CONTRACT, model_rounds=166.0),
            "pit_flag": dict(monthly.EXPECTED_CONTRACT, pit_verified=True),
            "strict_flag": dict(monthly.EXPECTED_CONTRACT, strict_pit=True),
            "preproc": dict(monthly.EXPECTED_CONTRACT, preprocessing_id="other"),
            "runtime": dict(monthly.EXPECTED_CONTRACT, runtime=dict(monthly.EXPECTED_CONTRACT["runtime"], xgboost="3.0.0")),
        }
        for label, c in cases.items():
            with self.subTest(case=label):
                b = self.bundle(f"b-{label}", contract=c)
                code, out = self.run_tool(b, out=os.path.join(self.tmp, f"o-{label}"))
                self.assertFailNoOutput(code, out)
                self.assertNotIn("unavailable_feature_lineage", self.stderr)
                self.assertEqual(self.calls, [])

    def test_validate_contract_bool_as_int_unit(self):
        c = copy.deepcopy(monthly.EXPECTED_CONTRACT)
        self.assertEqual(monthly.validate_contract(c), c)
        c["iteration_range"] = [0, 166.0]
        with self.assertRaises(monthly.MonthlyError):
            monthly.validate_contract(c)

    def test_package_preprocessing_id_exact(self):
        b = self.bundle(pkg_mut=lambda p: p.update(preprocessing_id="v3-exp-ratio-f64-gate89-model49-v2"))
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)
        self.assertIn("preprocessing_id", self.stderr)
        self.assertEqual(self.calls, [])

    def test_reference_must_be_pickle_mode(self):
        def mut(r):
            r["mode"] = "json"
            r["checks"] = {"repeat": True, "booster": True}
        b = self.bundle(ref_mut=mut)
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)

    def test_runtime_drift_before_model(self):
        cases = {"xgboost": runtime_ok(xgboost="2.1.3"), "python": runtime_ok(python="3.11.15"),
                 "omp": runtime_ok(env={"OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}),
                 "env_missing": runtime_ok(env={"OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
                                                "OPENBLAS_NUM_THREADS": None})}
        for label, rt in cases.items():
            with self.subTest(case=label):
                b = self.bundle(f"b-{label}")
                code, out = self.run_tool(b, out=os.path.join(self.tmp, f"o-{label}"), runtime=rt)
                self.assertFailNoOutput(code, out)
                self.assertEqual(self.calls, ["runtime"])

    def test_platform_may_differ(self):
        b = self.bundle()
        code, out = self.run_tool(b, runtime=runtime_ok(platform="Linux-other"))
        self.assertEqual(code, 0, self.stderr)

    def test_matrix_mismatch_fails_before_model(self):
        bad = "ab" * 32

        def pm(p):
            p["matrix_sha256"] = bad

        def rm(r):
            r["hashes"]["matrix"] = bad
        b = self.bundle(pkg_mut=pm, ref_mut=rm)
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)
        self.assertNotIn("load_model", self.calls)
        self.assertIn("verify_baseline", self.calls)

    def test_prediction_mismatch_fails_closed(self):
        b = self.bundle()
        arr = np.frombuffer(b.pred_bytes, dtype="<f4").copy()
        arr[0] = np.nextafter(arr[0], np.float32(10))
        code, out = self.run_tool(b, pred_bytes=arr.tobytes())
        self.assertFailNoOutput(code, out)
        self.assertIn("predict", self.calls)

    def test_ineffective_cpu_controls_rejected(self):
        b = self.bundle()
        bad = copy.deepcopy(FAKE_EXEC)
        bad["prepare_execution"]["booster_params"]["nthread"] = 4
        code, out = self.run_tool(b, execution=bad)
        self.assertFailNoOutput(code, out)
        self.assertIn("single-thread", self.stderr)
        self.assertNotIn("predict", self.calls)
        with self.assertRaises(monthly.MonthlyError):
            monthly.check_execution(bad, monthly.EXPECTED_CONTRACT)
        monthly.check_execution(copy.deepcopy(FAKE_EXEC), monthly.EXPECTED_CONTRACT)

    def test_two_dates_same_month_rejected(self):
        spec = DEFAULT_SPEC + [("2020-02-27", "A", True), ("2020-02-27", "B", True)]
        b = self.bundle(spec=spec)
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)
        self.assertNotIn("load_model", self.calls)

    def test_one_eligible_rejected(self):
        spec = DEFAULT_SPEC + [("2020-05-29", "A", True), ("2020-05-29", "B", False)]
        b = self.bundle(spec=spec)
        code, out = self.run_tool(b)
        self.assertFailNoOutput(code, out)
        self.assertIn("exactly 1 eligible", self.stderr)
        self.assertNotIn("load_model", self.calls)

    def test_empty_source_rejected(self):
        b = self.bundle()
        empty = b.df.iloc[0:0]
        code, out = self.run_tool(b, extra=[mock.patch.object(monthly, "_decode_parquet", lambda d: empty)])
        self.assertFailNoOutput(code, out)

    def test_existing_output_rejected_untouched(self):
        b = self.bundle()
        out = os.path.join(self.tmp, "exists")
        os.mkdir(out)
        with open(os.path.join(out, "keep"), "w") as fh:
            fh.write("x")
        code, _ = self.run_tool(b, out=out)
        self.assertEqual(code, 2)
        self.assertEqual(os.listdir(out), ["keep"])
        self.assertEqual(self.calls, [])
        self.loads.assert_not_called()

    def test_broken_symlink_output_rejected(self):
        b = self.bundle()
        out = os.path.join(self.tmp, "dangling")
        os.symlink(os.path.join(self.tmp, "nowhere"), out)
        code, _ = self.run_tool(b, out=out)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nowhere")))
        self.assertTrue(os.path.islink(out))

    def test_inputs_not_mutated(self):
        b = self.bundle()
        before = {n: Path(b.dir, n).read_bytes() for n in os.listdir(b.dir)}
        code, _ = self.run_tool(b)
        self.assertEqual(code, 0, self.stderr)
        after = {n: Path(b.dir, n).read_bytes() for n in os.listdir(b.dir)}
        self.assertEqual(before, after)

    def test_partial_write_failure_no_summary(self):
        orig = monthly._write_exclusive
        for victim in ("signals.json", monthly.SUMMARY_TMP):
            with self.subTest(victim=victim):
                def failing(path, data, victim=victim):
                    if os.path.basename(path) == victim:
                        with open(path, "xb") as fh:
                            fh.write(data[:3])
                        raise OSError(28, "No space left on device")
                    return orig(path, data)
                b = self.bundle(f"b-{victim}")
                out = os.path.join(self.tmp, f"o-{victim}")
                code, _ = self.run_tool(b, out=out, extra=[mock.patch.object(monthly, "_write_exclusive", failing)])
                self.assertEqual(code, 2)
                self.assertTrue(os.path.isdir(out))  # incomplete output is left, never auto-deleted
                self.assertFalse(os.path.lexists(os.path.join(out, monthly.SUMMARY_NAME)))
                self.assertFalse(os.path.lexists(os.path.join(out, monthly.SUMMARY_TMP)))

    def test_publish_failure_no_summary(self):
        b = self.bundle()
        out = os.path.join(self.tmp, "o")
        code, _ = self.run_tool(b, out=out, extra=[mock.patch.object(monthly, "_publish",
                                                                      side_effect=OSError(5, "I/O error"))])
        self.assertEqual(code, 2)
        self.assertFalse(os.path.lexists(os.path.join(out, monthly.SUMMARY_NAME)))
        self.assertFalse(os.path.lexists(os.path.join(out, monthly.SUMMARY_TMP)))


# ---------------------------------------------------------------- coverage helper
def small_frame(rows, cols=("a", "b")):
    """rows: (date, stock, values-tuple)."""
    idx = pd.MultiIndex.from_arrays([[r[1] for r in rows], pd.to_datetime([r[0] for r in rows])],
                                    names=["stock_id", "date"])
    return pd.DataFrame(np.asarray([r[2] for r in rows], dtype=np.float64), columns=list(cols), index=idx)


NAN = float("nan")


class CoverageTests(unittest.TestCase):
    def test_counts_overlap_and_gate_empty_retained(self):
        df = small_frame([("2021-01-29", "X", (1.0, 2.0)), ("2021-01-29", "Y", (NAN, NAN)),
                          ("2021-01-29", "Z", (0.5, 0.1)),
                          ("2021-02-26", "X", (NAN, 1.0)), ("2021-02-26", "Y", (2.0, NAN))])
        cov, keys = monthly.compute_coverage(df, ["a", "b"])
        jan, feb = cov["dates"]
        self.assertEqual((jan["raw_rows"], jan["eligible_rows"], jan["excluded_rows"]), (3, 2, 1))
        self.assertEqual(jan["missing_by_gate_column"], {"a": 1, "b": 1})  # overlapping, not summed
        self.assertEqual(feb["status"], "no_signal_gate_empty")
        self.assertEqual((feb["eligible_rows"], feb["excluded_rows"]), (0, 2))
        self.assertEqual(keys, [("2021-01-29", "X"), ("2021-01-29", "Z")])
        self.assertEqual(cov["totals"]["dates_no_signal_gate_empty"], 1)

    def test_sorting_invariance(self):
        rows = [("2021-02-26", "B", (1.0, 1.0)), ("2021-01-29", "Y", (NAN, 1.0)), ("2021-01-29", "X", (1.0, 1.0)),
                ("2021-02-26", "A", (1.0, 1.0)), ("2021-01-29", "W", (3.0, 1.0))]
        c1, k1 = monthly.compute_coverage(small_frame(rows), ["a", "b"])
        c2, k2 = monthly.compute_coverage(small_frame(list(reversed(rows))), ["a", "b"])
        self.assertEqual(c1, c2)
        self.assertEqual(k1, k2)
        self.assertEqual([e["legacy_label_date"] for e in c1["dates"]], ["2021-01-29", "2021-02-26"])

    def test_two_dates_same_month(self):
        df = small_frame([("2021-01-28", "X", (1.0, 1.0)), ("2021-01-28", "Y", (1.0, 1.0)),
                          ("2021-01-29", "X", (1.0, 1.0)), ("2021-01-29", "Y", (1.0, 1.0))])
        with self.assertRaisesRegex(monthly.MonthlyError, "distinct legacy_label_date"):
            monthly.compute_coverage(df, ["a", "b"])

    def test_one_eligible_rejected(self):
        df = small_frame([("2021-01-29", "X", (1.0, 1.0)), ("2021-01-29", "Y", (NAN, 1.0))])
        with self.assertRaisesRegex(monthly.MonthlyError, "exactly 1 eligible"):
            monthly.compute_coverage(df, ["a", "b"])

    def test_empty_rejected(self):
        df = small_frame([("2021-01-29", "X", (1.0, 1.0))]).iloc[0:0]
        with self.assertRaisesRegex(monthly.MonthlyError, "empty"):
            monthly.compute_coverage(df, ["a", "b"])

    def test_bad_index_and_columns(self):
        df = small_frame([("2021-01-29", "X", (1.0, 1.0)), ("2021-01-29", "Y", (1.0, 1.0))])
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_coverage(df.reset_index(), ["a", "b"])
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_coverage(df, ["a", "missing"])
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_coverage(df.swaplevel(), ["a", "b"])

    def test_non_midnight_dates_rejected(self):
        idx = pd.MultiIndex.from_arrays([["X", "Y"], pd.to_datetime(["2021-01-29 10:00", "2021-01-29 10:00"])],
                                        names=["stock_id", "date"])
        df = pd.DataFrame([[1.0, 1.0], [1.0, 1.0]], columns=["a", "b"], index=idx)
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_coverage(df, ["a", "b"])


# ---------------------------------------------------------------- rankings helper
class RankingTests(unittest.TestCase):
    D = "2022-03-31"

    def keys(self, *sids, d=None):
        return [[d or self.D, s] for s in sids]

    def test_basic_and_two_stock_gap_none(self):
        r = monthly.compute_rankings(self.keys("A", "B"), np.asarray([0.25, 0.5], dtype=np.float32))
        self.assertEqual(len(r), 1)
        e = r[0]
        self.assertEqual([x["stock_id"] for x in e["ranked"]], ["B", "A"])
        self.assertEqual(e["selected_stock_ids"], ["B", "A"])
        self.assertEqual(e["threshold"], 0.25)
        self.assertIsNone(e["second_third_gap"])
        self.assertEqual(e["month"], "2022-03")

    def test_tie_at_second_includes_all(self):
        r = monthly.compute_rankings(self.keys("E", "D", "C", "B", "A"),
                                     np.asarray([0.125, 0.5, 0.5, 0.5, 0.875], dtype=np.float32))[0]
        self.assertEqual([x["stock_id"] for x in r["ranked"]], ["A", "B", "C", "D", "E"])
        self.assertEqual(r["selected_stock_ids"], ["A", "B", "C", "D"])
        self.assertEqual(r["threshold"], 0.5)
        self.assertEqual(r["second_third_gap"], 0.0)
        self.assertEqual([x["rank"] for x in r["ranked"]], [1, 2, 3, 4, 5])

    def test_three_way_tie_signed_zero_permutation_invariant(self):
        keys = self.keys("A", "B", "C", "D")
        scores = np.asarray([0.0, -0.0, 0.0, -0.5], dtype=np.float32)
        r = monthly.compute_rankings(keys, scores)[0]
        self.assertEqual([x["stock_id"] for x in r["ranked"]], ["A", "B", "C", "D"])
        self.assertEqual(r["selected_stock_ids"], ["A", "B", "C"])
        self.assertEqual(r["second_third_gap"], 0.0)
        self.assertFalse(np.signbit(r["second_third_gap"]))
        ref = json.dumps(r)
        for perm in ([3, 2, 1, 0], [1, 0, 3, 2], [2, 3, 0, 1]):
            pk = [keys[i] for i in perm]
            ps = scores[perm]
            self.assertEqual(json.dumps(monthly.compute_rankings(pk, ps)[0]), ref)

    def test_unordered_keys_canonicalized(self):
        k = [["2022-04-29", "B"], ["2022-03-31", "B"], ["2022-04-29", "A"], ["2022-03-31", "A"]]
        s = np.asarray([0.5, 0.25, 0.75, 0.125], dtype=np.float32)
        r = monthly.compute_rankings(k, s)
        self.assertEqual([e["legacy_label_date"] for e in r], ["2022-03-31", "2022-04-29"])
        order = [0, 2, 1, 3]
        self.assertEqual(monthly.compute_rankings([k[i] for i in order], s[order]), r)

    def test_duplicate_keys_rejected(self):
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_rankings(self.keys("A", "A", "B"), np.asarray([0.5, 0.25, 0.0], dtype=np.float32))

    def test_bad_scores_rejected(self):
        k = self.keys("A", "B")
        bad = [np.asarray([np.nan, 0.5], dtype=np.float32), np.asarray([np.inf, 0.5], dtype=np.float32),
               np.asarray([-np.inf, 0.5]), [True, False], np.asarray([True, False]), [1, 2],
               np.asarray([1, 2], dtype=np.int32), [0.1, 0.5], np.asarray([0.5], dtype=np.float32),
               np.asarray([0.5, 0.25, 0.0], dtype=np.float32), [np.bool_(True), 0.5], "ab"]
        for s in bad:
            with self.subTest(scores=repr(s)):
                with self.assertRaises(monthly.MonthlyError):
                    monthly.compute_rankings(k, s)

    def test_single_row_date_rejected(self):
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_rankings(self.keys("A"), np.asarray([0.5], dtype=np.float32))

    def test_two_dates_same_month_rejected(self):
        k = self.keys("A", "B", d="2022-03-30") + self.keys("A", "B", d="2022-03-31")
        with self.assertRaises(monthly.MonthlyError):
            monthly.compute_rankings(k, np.asarray([0.5, 0.25, 0.5, 0.25], dtype=np.float32))

    def test_cross_check_with_replay_per_date(self):
        k = self.keys("A", "B", "C", "D")
        s = np.asarray([0.5, 0.5, 0.25, 0.75], dtype=np.float32)
        r = monthly.compute_rankings(k, s)
        monthly.cross_check_replay(k, s, r)
        tampered = copy.deepcopy(r)
        tampered[0]["ranked"][0], tampered[0]["ranked"][1] = tampered[0]["ranked"][1], tampered[0]["ranked"][0]
        with self.assertRaises(monthly.MonthlyError):
            monthly.cross_check_replay(k, s, tampered)

    def test_build_signals_reconciles(self):
        df = small_frame([("2021-01-29", "X", (1.0, 1.0)), ("2021-01-29", "Y", (1.0, 1.0)),
                          ("2021-02-26", "X", (NAN, 1.0)), ("2021-02-26", "Y", (NAN, 1.0))])
        cov, keys = monthly.compute_coverage(df, ["a", "b"])
        r = monthly.compute_rankings([list(k) for k in keys], np.asarray([0.5, 0.25], dtype=np.float32))
        sig = monthly.build_signals(cov, r)
        self.assertEqual([m["status"] for m in sig["months"]], ["ranked", "no_signal_gate_empty"])
        with self.assertRaises(monthly.MonthlyError):
            monthly.build_signals(cov, [])


if __name__ == "__main__":
    unittest.main()
