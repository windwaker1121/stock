"""Tests for pipeline.py (synthetic data, mocked model/rebuild; no real model, no 500MB CSV).

Dependency modules (full_features/monthly/variants/replay) are located, in this order:
  1. $FULL_REBUILD_DEPS_DIR (flat directory with the four .py files)
  2. installed repo layout: <tools>/full_features/..., <tools>/monthly_offline/... next to
     <tools>/full_rebuild/ (where this file is installed)
  3. ./dependencies/ next to this file (delivery layout)
They are loaded with pipeline.import_tools (exec of the bytes, unchanged). Tests that need
them or numpy/pandas are SKIPPED (not failed) when unavailable - check the skip count.
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import pipeline  # noqa: E402  (stdlib-only at import time)

DEPS = ("full_features.py", "monthly.py", "variants.py", "replay.py")
MODS = None
DEP_BYTES = None


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _find_deps():
    cands = []
    env = os.environ.get("FULL_REBUILD_DEPS_DIR")
    if env:
        cands.append({n: os.path.join(env, n) for n in DEPS})
    tools_root = os.path.dirname(HERE)
    cands.append({n: os.path.join(tools_root, pipeline.TOOL_DIRS[n], n) for n in DEPS})
    cands.append({n: os.path.join(HERE, "dependencies", n) for n in DEPS})
    for c in cands:
        if all(os.path.isfile(p) for p in c.values()):
            return c
    return None


def setUpModule():
    global MODS, DEP_BYTES
    paths = _find_deps()
    if paths is None:
        return
    DEP_BYTES = {}
    for n in DEPS:
        with open(paths[n], "rb") as fh:
            DEP_BYTES[n] = fh.read()
    try:
        import numpy  # noqa: F401
        import pandas  # noqa: F401
    except ImportError:
        return
    MODS = pipeline.import_tools(paths, dict(DEP_BYTES))


def make_layout(root, overrides=None):
    """<root>/tools/<fixed dirs>/<files>; returns (dir of pipeline.py, {name: sha})."""
    with open(pipeline.__file__, "rb") as fh:
        content = {"pipeline.py": fh.read()}
    for n in DEPS:
        content[n] = DEP_BYTES[n] if DEP_BYTES else f"# placeholder {n}\n".encode()
    content.update(overrides or {})
    for n, data in content.items():
        d = os.path.join(root, "tools", pipeline.TOOL_DIRS[n])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, n), "wb") as fh:
            fh.write(data)
    return os.path.join(root, "tools", "full_rebuild"), {n: sha(b) for n, b in content.items()}


def write_bundle(bdir, blobs, tool_hashes, manifest=None):
    os.makedirs(bdir)
    for r in pipeline.ROLES:
        with open(os.path.join(bdir, pipeline.BASENAMES[r]), "wb") as fh:
            fh.write(blobs[r])
    if manifest is None:
        manifest = {"schema": pipeline.MANIFEST_SCHEMA,
                    "files": {r: {"path": pipeline.BASENAMES[r], "sha256": sha(blobs[r])} for r in pipeline.ROLES},
                    "tools": dict(tool_hashes)}
    mb = json.dumps(manifest, indent=1).encode()
    mpath = os.path.join(bdir, "manifest.json")
    with open(mpath, "wb") as fh:
        fh.write(mb)
    return mpath, sha(mb)


def dummy_blobs():
    return {r: f"dummy {r}\n".encode() for r in pipeline.ROLES}


# ------------------------------------------------------------------ synthetic fixture
PRICES_CSV = (b"stock_id,date,open,close,high,low,volume,pe,pn,dy\n"
              b"2330,2024-03-29,1,2,3,4,5,6,7,8\n"
              b"0050,2024-03-29,1,2,3,4,5,\\N,7,8\n"
              b"1101,2024-02-29,1,2,3,4,5,6,7,8\n")
REVENUES_CSV = b"stock_id,date,rev\n2330,2024-03-10,100\n0050,2024-03-10,\\N\n"
CSV_STOCK_ORDER = ["2330", "0050", "1101"]


class FakeModel:
    missing = float("nan")

    def __init__(self, pred_bytes, rec):
        self.pred_bytes, self.rec = pred_bytes, rec

    def _arr(self):
        import numpy as np
        return np.frombuffer(self.pred_bytes, dtype="<f4").copy()

    def predict(self, frame):
        self.rec.predict_frames.append(frame.to_numpy(copy=True))
        return self._arr()

    def get_booster(self):
        return types.SimpleNamespace(predict=lambda dm, iteration_range: self._arr())


FAKE_XGB = types.SimpleNamespace(DMatrix=lambda frame, **kw: frame)
_FIXTURE = None


def make_fixture():
    """Small consistent bundle. Expected hashes come from the dependency functions applied to an
    independently built frame; the success test cross-checks matrix.bin with plain numpy."""
    global _FIXTURE
    if _FIXTURE is not None:
        return _FIXTURE
    import numpy as np
    import pandas as pd
    M, V, F = MODS.monthly, MODS.variants, MODS.full_features
    names = [f"f{i:03d}" for i in range(115)]
    fn, gf = names[:49], names[:89]
    dates = ["2024-01-31", "2024-02-29", "2024-03-29"]
    stocks = ["2330", "1101", "0050", "9999"]  # given (unsorted) order must be kept
    fkeys = [(d, s) for d in dates for s in stocks]
    rng = np.random.default_rng(7)
    matrix = rng.normal(0.0, 1.5, size=(12, 115))
    matrix[5, 60] = np.nan   # gate-only column -> row excluded (date 2 keeps 3 eligible rows)
    matrix[2, 100] = np.nan  # non-gate column -> row stays eligible
    idx = pd.MultiIndex.from_arrays([[k[1] for k in fkeys], pd.to_datetime([k[0] for k in fkeys])],
                                    names=["stock_id", "date"])
    df = pd.DataFrame(matrix.copy(), index=idx, columns=names)
    coverage, _ = M.compute_coverage(df, gf)
    rkeys, mm = V.build_variant(df, V.BASELINE, fn, gf)
    preds = [float(((i * 7) % 11 + 1) / 64.0) for i in range(len(rkeys))]
    pred_bytes = struct.pack("<%df" % len(preds), *preds)
    rankings = M.compute_rankings(rkeys, np.frombuffer(pred_bytes, dtype="<f4"))
    signals = M.build_signals(coverage, rankings)
    package = {"schema_version": 1, "baseline_mode": "legacy_compatibility", "feature_names": fn,
               "gate_features": gf, "matrix_dtype": "<f8", "preprocessing_id": M.PREPROCESSING_ID,
               "nan_policy": "allow", "artifacts": {"active_model": "c" * 64, "feature_cache_parquet": "d" * 64},
               "shape": [len(rkeys), 49], "matrix_sha256": "e" * 64, "row_keys": rkeys}
    model_bytes = b'{"learner": "synthetic stub, never parsed by pipeline"}\n'
    reference = {"schema": "real-model-replay/1", "status": "ok", "mode": "pickle",
                 "hashes": {"package": sha(json.dumps(package).encode()), "matrix": "e" * 64,
                            "source_pickle": "c" * 64, "exported_json": sha(model_bytes)},
                 "feature_names": fn, "row_keys": rkeys, "shape": [len(rkeys), 49], "prediction_dtype": "<f4",
                 "predictions": preds, "predictions_sha256": sha(pred_bytes),
                 "execution": {"iteration_range": [0, 166]},
                 "checks": {"repeat": True, "booster": True, "json_roundtrip": True}}
    catalog = {"schema": pipeline.CATALOG_SCHEMA,
               "features": [{"name": n, "family": "stub", "talib": None} for n in names],
               "model_features": fn, "gate_features": gf,
               "claims": {"cache_provenance_verified": False, "point_in_time_verified": False,
                          "feature_values_rebuilt": True}}  # old metadata: must be ignored
    context = {"schema": "full-feature-context/1", "start_date": "2023-01-01", "mode": "candidate_legacy",
               "source_universe": sorted(stocks), "selected_stocks": stocks, "sample_dates": dates,
               "revenue_shift": True, "month_offset_days": 0,
               "claims": {"point_in_time_verified": False, "cache_provenance_verified": False}}
    contract = {"schema": pipeline.CONTRACT_SCHEMA, "pipeline": pipeline.CONTRACT_PIPELINE,
                "temporal_mode": "legacy_replay", "inference_contract": copy.deepcopy(M.EXPECTED_CONTRACT),
                "feature_runtime": dict(pipeline.FEATURE_RUNTIME),
                "expected": {"feature_shape": [12, 115], "model_shape": [len(rkeys), 49],
                             "features_sha256": sha(np.ascontiguousarray(matrix, "<f8").tobytes()),
                             "model_matrix_sha256": sha(np.ascontiguousarray(mm, "<f8").tobytes()),
                             "predictions_sha256": sha(pred_bytes),
                             "coverage_sha256": sha(V.dumps_strict(coverage)),
                             "signals_sha256": sha(V.dumps_strict(signals))},
                "claims": {k: False for k in pipeline.CLAIM_KEYS}}
    report = {"schema": F.REPORT_SCHEMA, "status": F.REPORT_STATUS,
              "runtime": dict(pipeline.FEATURE_RUNTIME, talib_unstable_periods={"SMA": 0, "STOCH": 0},
                              indicator_factory="talib.abstract.Function"),
              "claims": {"point_in_time_verified": False, "cache_provenance_verified": False},
              "all_requested_features_computed": True}
    execution = {"iteration_range": [0, 166], "model_rounds": 166, "prepare_info": {},
                 "prepare_execution": {"n_jobs": 1, "dmatrix_nthread": 1, "iteration_range": [0, 166],
                                       "booster_params": {"nthread": 1, "device": "cpu"}, "missing": "nan",
                                       "effective_cpu_controls": {"wrapper_n_jobs": 1}}}
    runtime = dict(M.EXPECTED_CONTRACT["runtime"], platform="synthetic", env={k: "1" for k in M.THREAD_ENV})
    _FIXTURE = types.SimpleNamespace(
        names=names, fn=fn, gf=gf, fkeys=fkeys, matrix=matrix, pred_bytes=pred_bytes, report=report,
        execution=execution, runtime=runtime,
        objs={"prices": PRICES_CSV, "revenues": REVENUES_CSV, "context": context, "catalog": catalog,
              "package": package, "reference": reference, "model": model_bytes, "contract": contract})
    return _FIXTURE


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def require_mods(self):
        if MODS is None:
            self.skipTest("dependency modules or numpy/pandas unavailable (see module docstring)")
        return make_fixture()

    def require_pandas(self):
        try:
            import pandas
        except ImportError:
            self.skipTest("pandas unavailable")
        return pandas

    def run_fixture(self, mutate=None, pred_bytes=None, extra_patches=()):
        fx = self.require_mods()
        root = tempfile.mkdtemp(dir=self.tmp)
        objs = copy.deepcopy(fx.objs)
        if mutate:
            mutate(objs)
        blobs = {r: v if isinstance(v, bytes) else json.dumps(v).encode() for r, v in objs.items()}
        here, tool_hashes = make_layout(root)
        mpath, msha = write_bundle(os.path.join(root, "bundle"), blobs, tool_hashes)
        parent = os.path.join(root, "out")
        os.mkdir(parent)
        rec = types.SimpleNamespace(rebuild_calls=[], predict_frames=[], error=None, summary=None,
                                    out=os.path.join(parent, "new"), objs=objs)

        def fake_rebuild(prices, revenues, context, specs):
            rec.rebuild_calls.append((prices, revenues, context, specs))
            return fx.matrix.copy(), list(fx.fkeys), list(fx.names), copy.deepcopy(fx.report)
        rec.load_model = mock.Mock(return_value=(FakeModel(pred_bytes or fx.pred_bytes, rec),
                                                 copy.deepcopy(fx.execution)))
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(pipeline, "_HERE", here))
            st.enter_context(mock.patch.object(pipeline, "import_tools", return_value=MODS))
            st.enter_context(mock.patch.object(pipeline, "_runtime_versions", return_value=fx.runtime))
            st.enter_context(mock.patch.object(pipeline, "_import_xgb", return_value=FAKE_XGB))
            st.enter_context(mock.patch.object(MODS.full_features, "rebuild", side_effect=fake_rebuild))
            st.enter_context(mock.patch.object(MODS.variants, "load_model", rec.load_model))
            for p in extra_patches:
                st.enter_context(p)
            try:
                rec.summary = pipeline.run(mpath, msha, rec.out)
            except Exception as exc:  # noqa: BLE001
                rec.error = exc
        return rec

    def assert_rejected(self, rec, fragment, model_loaded=False):
        self.assertIsNotNone(rec.error, "expected a fail-closed error")
        self.assertIn(fragment, str(rec.error))
        self.assertFalse(os.path.lexists(rec.out), "no output dir may exist after a pre-write failure")
        self.assertEqual(rec.load_model.called, model_loaded)

    def dummy_run(self, blobs=None, tool_overrides=None, after=None, manifest=None):
        root = tempfile.mkdtemp(dir=self.tmp)
        here, hashes = make_layout(root)
        blobs = blobs or dummy_blobs()
        mpath, msha = write_bundle(os.path.join(root, "bundle"), blobs, hashes, manifest)
        if after:
            after(root, mpath)
        out = os.path.join(root, "new")
        imp = mock.Mock(side_effect=AssertionError("import_tools must not be reached"))
        with mock.patch.object(pipeline, "_HERE", here), mock.patch.object(pipeline, "import_tools", imp):
            with self.assertRaises(pipeline.PipelineError) as cm:
                pipeline.run(mpath, msha, out)
        self.assertFalse(os.path.lexists(out))
        imp.assert_not_called()
        return str(cm.exception)


# ------------------------------------------------------------------ stdlib-only tests
class ManifestAndIO(Base):
    def _manifest(self):
        return {"schema": pipeline.MANIFEST_SCHEMA,
                "files": {r: {"path": pipeline.BASENAMES[r], "sha256": "a" * 64} for r in pipeline.ROLES},
                "tools": {n: "b" * 64 for n in pipeline.TOOL_NAMES}}

    def test_parse_manifest_exact(self):
        ok = pipeline.parse_manifest(self._manifest())
        self.assertEqual(ok["files"]["prices"], ("prices.csv", "a" * 64))
        self.assertEqual(set(ok["tools"]), set(pipeline.TOOL_NAMES))
        bad = []
        for mut in (lambda m: m.update(extra=1), lambda m: m.pop("tools"), lambda m: m.update(schema="x"),
                    lambda m: m["files"].pop("model"), lambda m: m["files"].update(source={"path": "s", "sha256": "a" * 64}),
                    lambda m: m["files"]["prices"].update(path="../prices.csv"),
                    lambda m: m["files"]["prices"].update(path="/bundle/prices.csv"),
                    lambda m: m["files"]["context"].update(path="catalog.json"),
                    lambda m: m["files"]["model"].update(sha256="A" * 64),
                    lambda m: m["files"]["model"].update(extra=True),
                    lambda m: m["tools"].update({"other.py": "b" * 64}),
                    lambda m: m["tools"].pop("pipeline.py"),
                    lambda m: m["tools"].update({"replay.py": "b" * 63})):
            m = self._manifest()
            mut(m)
            bad.append(m)
        for m in bad:
            with self.subTest(m=m), self.assertRaises(pipeline.PipelineError):
                pipeline.parse_manifest(m)

    def test_loads_strict_rejects(self):
        self.assertEqual(pipeline.loads_strict(b'{"a": 1.5}', "x"), {"a": 1.5})
        for data in (b'{"a": 1, "a": 2}', b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}',
                     b'{"a": 1e400}', b'\xff', b'{"a": }'):
            with self.subTest(data=data), self.assertRaises(pipeline.PipelineError):
                pipeline.loads_strict(data, "x")

    def test_read_regular_rejects_symlink_and_fifo(self):
        real = os.path.join(self.tmp, "real")
        with open(real, "wb") as fh:
            fh.write(b"abc")
        self.assertEqual(pipeline.read_regular(real, "real"), b"abc")
        link = os.path.join(self.tmp, "link")
        os.symlink(real, link)
        with self.assertRaises(pipeline.PipelineError):
            pipeline.read_regular(link, "link")
        with self.assertRaises(pipeline.PipelineError):
            pipeline.read_regular(self.tmp, "dir")
        if hasattr(os, "mkfifo"):
            fifo = os.path.join(self.tmp, "fifo")
            os.mkfifo(fifo)
            with self.assertRaises(pipeline.PipelineError) as cm:  # O_NONBLOCK: must not hang
                pipeline.read_regular(fifo, "fifo")
            self.assertIn("not a regular file", str(cm.exception))

    def test_manifest_hash_checked_before_json(self):
        def corrupt(root, mpath):
            with open(mpath, "wb") as fh:
                fh.write(b'{"schema": NaN, "schema": 1')
        msg = self.dummy_run(after=corrupt)
        self.assertIn("manifest sha256 mismatch", msg)

    def test_input_hash_failure_before_parse_no_output(self):
        def corrupt(root, mpath):
            with open(os.path.join(os.path.dirname(mpath), "contract.json"), "wb") as fh:
                fh.write(b"{not json")
        with mock.patch.object(pipeline, "parse_contract", side_effect=AssertionError("parsed")), \
                mock.patch.object(pipeline, "parse_csv", side_effect=AssertionError("parsed")):
            msg = self.dummy_run(after=corrupt)
        self.assertIn("contract.json: sha256 mismatch", msg)

        def link(root, mpath):  # a symlinked input is rejected even if the target hash matches
            p = os.path.join(os.path.dirname(mpath), "prices.csv")
            os.rename(p, p + ".real")
            os.symlink(p + ".real", p)
        self.assertIn("prices.csv: cannot open", self.dummy_run(after=link))

    def test_tool_hash_failure_before_import(self):
        def tamper(root, mpath):
            with open(os.path.join(root, "tools", "preprocessing_variants", "variants.py"), "ab") as fh:
                fh.write(b"\n# tampered\n")
        self.assertIn("tool variants.py: sha256 mismatch", self.dummy_run(after=tamper))

        def tamper_self(root, mpath):
            with open(os.path.join(root, "tools", "full_rebuild", "pipeline.py"), "ab") as fh:
                fh.write(b"\n")
        self.assertIn("tool pipeline.py: sha256 mismatch", self.dummy_run(after=tamper_self))

    def test_tool_paths_fixed_layout(self):
        paths = pipeline.tool_paths("/x/tools/full_rebuild")
        self.assertEqual(paths, {"pipeline.py": "/x/tools/full_rebuild/pipeline.py",
                                 "full_features.py": "/x/tools/full_features/full_features.py",
                                 "monthly.py": "/x/tools/monthly_offline/monthly.py",
                                 "variants.py": "/x/tools/preprocessing_variants/variants.py",
                                 "replay.py": "/x/tools/model_replay/replay.py"})
        with self.assertRaises(pipeline.PipelineError):
            pipeline.tool_paths("/x/tools/elsewhere")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            pipeline.main(["--manifest", "m", "--expected-manifest-sha256", "a" * 64, "--output", "o",
                           "--module-path", "/evil"])  # no CLI option for arbitrary module paths
        self.assertEqual(cm.exception.code, 2)

    def test_import_tools_uses_verified_bytes(self):
        paths = {}
        for n in pipeline.TOOL_NAMES:
            paths[n] = os.path.join(self.tmp, n)
            with open(paths[n], "wb") as fh:
                fh.write(b"raise RuntimeError('disk bytes must never execute')\n")
        blobs = {"replay.py": b"VALUE = 'verified'\n", "variants.py": b"import replay\nV = replay.VALUE\n",
                 "full_features.py": b"from dataclasses import dataclass\n@dataclass\nclass A:\n    x: int = 1\n",
                 "monthly.py": b"import replay, variants\nOK = (replay.VALUE, variants.V)\n"}
        with mock.patch.dict(sys.modules):
            mods = pipeline.import_tools(paths, blobs)
            self.assertEqual(mods.monthly.OK, ("verified", "verified"))
            self.assertEqual(mods.full_features.A().x, 1)
            self.assertEqual(mods.replay.__file__, paths["replay.py"])

    def test_existing_output_rejected_before_reading(self):
        existing_file = os.path.join(self.tmp, "file")
        existing_dir = os.path.join(self.tmp, "dir")
        broken = os.path.join(self.tmp, "broken")
        with open(existing_file, "wb"):
            pass
        os.mkdir(existing_dir)
        os.symlink(os.path.join(self.tmp, "missing"), broken)
        no_parent = os.path.join(self.tmp, "nope", "new")
        with mock.patch.object(pipeline, "read_regular", side_effect=AssertionError("read")):
            for out in (existing_file, existing_dir, broken, no_parent):
                with self.subTest(out=out), self.assertRaises(pipeline.PipelineError):
                    pipeline.run(os.path.join(self.tmp, "manifest.json"), "a" * 64, out)

    def test_main_exit2_short_stderr_and_baseexception_propagates(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = pipeline.main(["--manifest", os.path.join(self.tmp, "missing.json"),
                                "--expected-manifest-sha256", "a" * 64, "--output", os.path.join(self.tmp, "o")])
        self.assertEqual(rc, 2)
        text = err.getvalue()
        self.assertTrue(text.startswith("FAILED"))
        self.assertNotIn("Traceback", text)
        self.assertEqual(len(text.strip().splitlines()), 1)
        self.assertFalse(os.path.lexists(os.path.join(self.tmp, "o")))
        with mock.patch.object(pipeline, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                pipeline.main(["--manifest", "m", "--expected-manifest-sha256", "a" * 64, "--output", "o"])


class CatalogStrict(Base):
    def test_parse_catalog_strict(self):
        names = [f"f{i:03d}" for i in range(115)]
        info = {"feature_names": names[:49], "gate_features": names[:89]}

        def cat():
            return {"schema": pipeline.CATALOG_SCHEMA, "features": [{"name": n, "family": "x"} for n in names],
                    "model_features": names[:49], "gate_features": names[:89],
                    "claims": {"cache_provenance_verified": False, "point_in_time_verified": False,
                               "feature_values_rebuilt": True}}
        out = pipeline.parse_catalog(cat(), info)
        self.assertEqual(out["names"], names)
        muts = (lambda c: c.update(schema="other"), lambda c: c["features"].pop(),
                lambda c: c["features"].__setitem__(1, {"name": "f000"}),
                lambda c: c["features"].__setitem__(1, {"name": ""}),
                lambda c: c.update(model_features=list(reversed(names[:49]))),
                lambda c: c.update(gate_features=names[:88]), lambda c: c.pop("model_features"),
                lambda c: c["claims"].update(point_in_time_verified=True),
                lambda c: c["claims"].update(cache_provenance_verified=0),
                lambda c: c["claims"].pop("cache_provenance_verified"))
        for i, m in enumerate(muts):
            c = cat()
            m(c)
            with self.subTest(i=i), self.assertRaises(pipeline.PipelineError):
                pipeline.parse_catalog(c, info)


class CsvParsing(Base):
    def test_repeated_revenue_labels_keep_datetime64_ns(self):
        pd = self.require_pandas()
        dates = ["2024-03-10", "2024-02-10", "2024-01-10"]
        rows = [f"S{i:03d},{date},10.0" for i in range(60) for date in dates]
        data = ("stock_id,date,rev\n" + "\n".join(rows) + "\n").encode()
        frame = pipeline.parse_csv(data, pipeline.REVENUE_COLUMNS, "revenues.csv", pd)
        self.assertEqual(str(frame["date"].dtype), "datetime64[ns]")
        self.assertEqual(frame["stock_id"].tolist(), [f"S{i:03d}" for i in range(60) for _ in dates])
        self.assertEqual(frame["date"].dt.strftime("%Y-%m-%d").tolist(), dates * 60)
        self.assertTrue((frame["rev"] == 10.0).all())

    def test_parse_csv_order_na_round_trip(self):
        pd = self.require_pandas()
        data = (b"stock_id,date,open,close,high,low,volume,pe,pn,dy\n"
                b"2330,2024-01-03,0.1,1.0000000000000002,3,4,5,\\N,7,8\n"
                b"0050,2024-01-02,10,11,12,13,14,15,16,17\n"
                b"2330,2024-01-02,1,2,3,4,5,6,\\N,8\n")
        df = pipeline.parse_csv(data, pipeline.PRICE_COLUMNS, "prices.csv", pd)
        self.assertEqual(list(df.columns), list(pipeline.PRICE_COLUMNS))
        self.assertEqual(df["stock_id"].tolist(), ["2330", "0050", "2330"])  # file order, leading zero kept
        self.assertEqual(df["stock_id"].dtype, object)
        self.assertTrue(all(type(s) is str for s in df["stock_id"]))
        self.assertEqual(str(df["date"].dtype), "datetime64[ns]")
        self.assertEqual([str(d.date()) for d in df["date"]], ["2024-01-03", "2024-01-02", "2024-01-02"])
        self.assertTrue(df["pe"].isna().tolist() == [True, False, False])
        self.assertTrue(df["pn"].isna().tolist() == [False, False, True])
        self.assertEqual(struct.pack("<d", df["close"].iloc[0]), struct.pack("<d", float("1.0000000000000002")))
        self.assertEqual(struct.pack("<d", df["open"].iloc[0]), struct.pack("<d", 0.1))
        for c in pipeline.PRICE_COLUMNS[2:]:
            self.assertEqual(str(df[c].dtype), "float64")
        rev = pipeline.parse_csv(b"stock_id,date,rev\r\n9999,2024-02-10,\\N\r\n", pipeline.REVENUE_COLUMNS,
                                 "revenues.csv", pd)
        self.assertTrue(rev["rev"].isna().all())

    def test_parse_csv_rejects_columns(self):
        pd = self.require_pandas()
        bad = (b"date,stock_id,rev\n2024-01-01,1,2\n", b"stock_id,date,rev,extra\n1,2024-01-01,2,3\n",
               b"stock_id,date\n1,2024-01-01\n", b"\xef\xbb\xbfstock_id,date,rev\n1,2024-01-01,2\n",
               b"stock_id,date,rev\n1,2024-01-01,2,9\n", b"stock_id,date,rev\n1,2024-01-01,abc\n",
               b"stock_id,date,rev\n1,not-a-date,2\n")
        for data in bad:
            with self.subTest(data=data), self.assertRaises(pipeline.PipelineError):
                pipeline.parse_csv(data, pipeline.REVENUE_COLUMNS, "revenues.csv", pd)


# ------------------------------------------------------------------ dependency-backed tests
class ContractAndFeatures(Base):
    def test_parse_contract_strict(self):
        fx = self.require_mods()
        M = MODS.monthly
        good = fx.objs["contract"]
        parsed = pipeline.parse_contract(copy.deepcopy(good), M)
        self.assertEqual(parsed["claims"], {k: False for k in pipeline.CLAIM_KEYS})
        muts = [lambda c: c.update(temporal_mode="market"), lambda c: c.update(temporal_mode="system"),
                lambda c: c.update(temporal_mode="pit"), lambda c: c.update(temporal_mode=True),
                lambda c: c["claims"].update(point_in_time_verified=True),
                lambda c: c["claims"].update(execution_backtest_performed=0),
                lambda c: c["claims"].update(extra=False), lambda c: c.update(extra=1),
                lambda c: c.update(schema="full-rebuild-contract/2"), lambda c: c.update(pipeline="other"),
                lambda c: c["expected"].update(feature_shape=[True, 115]),
                lambda c: c["expected"].update(feature_shape=[12, 114]),
                lambda c: c["expected"].update(feature_shape=[0, 115]),
                lambda c: c["expected"].update(model_shape=[11.0, 49]),
                lambda c: c["expected"].update(model_shape=[11, 48]),
                lambda c: c["expected"].update(features_sha256="A" * 64),
                lambda c: c["expected"].pop("signals_sha256"),
                lambda c: c["feature_runtime"].update(talib_compatibility=False),
                lambda c: c["feature_runtime"].update(talib_c="0.6.4"),
                lambda c: c["feature_runtime"].update(extra="x"),
                lambda c: c["inference_contract"].update(model_rounds=166.0),
                lambda c: c["inference_contract"].update(temporal_mode="market")]
        for i, m in enumerate(muts):
            c = copy.deepcopy(good)
            m(c)
            with self.subTest(i=i), self.assertRaises((pipeline.PipelineError, M.MonthlyError)):
                pipeline.parse_contract(c, M)

    def test_check_feature_result_rejects(self):
        fx = self.require_mods()
        import numpy as np
        contract = pipeline.parse_contract(copy.deepcopy(fx.objs["contract"]), MODS.monthly)

        def call(matrix, keys, names, report):
            return pipeline.check_feature_result(matrix, keys, names, report, ff=MODS.full_features,
                                                 variants=MODS.variants, np=np, contract=contract,
                                                 catalog_names=fx.names, context=fx.objs["context"])
        data, keys = call(fx.matrix, list(fx.fkeys), list(fx.names), copy.deepcopy(fx.report))
        self.assertEqual(data, np.ascontiguousarray(fx.matrix, "<f8").tobytes())
        self.assertEqual(keys, [list(k) for k in fx.fkeys])

        def rep(**kw):
            r = copy.deepcopy(fx.report)
            r["runtime"].update(kw)
            return r
        changed = fx.matrix.copy()
        changed[0, 0] += 1e-12
        cases = {
            "float32": (fx.matrix.astype(np.float32), fx.fkeys, fx.names, fx.report),
            "big_endian": (fx.matrix.astype(">f8"), fx.fkeys, fx.names, fx.report),
            "shape": (fx.matrix[:-1], fx.fkeys[:-1], fx.names, fx.report),
            "names_order": (fx.matrix, fx.fkeys, list(reversed(fx.names)), fx.report),
            "dup_keys": (fx.matrix, [fx.fkeys[0]] * 12, fx.names, fx.report),
            "stock_major": (fx.matrix, sorted(fx.fkeys, key=lambda k: (k[1], k[0])), fx.names, fx.report),
            "compat_bool": (fx.matrix, fx.fkeys, fx.names, rep(talib_compatibility=False)),
            "unstable": (fx.matrix, fx.fkeys, fx.names, rep(talib_unstable_periods={"SMA": 1})),
            "unstable_bool": (fx.matrix, fx.fkeys, fx.names, rep(talib_unstable_periods={"SMA": False})),
            "injected": (fx.matrix, fx.fkeys, fx.names, rep(talib="injected", indicator_factory="injected")),
            "pandas_drift": (fx.matrix, fx.fkeys, fx.names, rep(pandas="2.2.2")),
            "claims": (fx.matrix, fx.fkeys, fx.names,
                       dict(copy.deepcopy(fx.report), claims={"point_in_time_verified": True,
                                                              "cache_provenance_verified": False})),
            "not_all": (fx.matrix, fx.fkeys, fx.names,
                        dict(copy.deepcopy(fx.report), all_requested_features_computed=False)),
            "hash": (changed, fx.fkeys, fx.names, fx.report),
        }
        for name, (m, k, n, r) in cases.items():
            with self.subTest(case=name), self.assertRaises(pipeline.PipelineError):
                call(m, list(k), list(n), copy.deepcopy(r))


class EndToEnd(Base):
    def test_end_to_end_success_all_values_from_rebuild(self):
        fx = self.require_mods()
        import numpy as np
        V = MODS.variants
        rec = self.run_fixture()
        self.assertIsNone(rec.error, rec.error)
        out = rec.out
        files = set(os.listdir(out))
        self.assertEqual(files, {"features.f64.bin", "feature_keys.json", "feature_names.json",
                                 "feature-report.json", "matrix.bin", "row_keys.json", "predictions.bin",
                                 "coverage.json", "signals.json", "summary.json"})
        # rebuild called once with the catalog specs and the CSV exactly as given
        self.assertEqual(len(rec.rebuild_calls), 1)
        prices, revenues, context, specs = rec.rebuild_calls[0]
        self.assertEqual(specs, rec.objs["catalog"]["features"])
        self.assertEqual(context, rec.objs["context"])
        self.assertEqual(prices["stock_id"].tolist(), CSV_STOCK_ORDER)
        self.assertTrue(np.isnan(prices["pe"].iloc[1]) and np.isnan(revenues["rev"].iloc[1]))

        def read(name):
            with open(os.path.join(out, name), "rb") as fh:
                return fh.read()
        self.assertEqual(read("features.f64.bin"), np.ascontiguousarray(fx.matrix, "<f8").tobytes())
        # independent numpy derivation of the model matrix from the rebuilt 115 columns
        eligible = [i for i in range(12) if not np.isnan(fx.matrix[i, :89]).any()]
        order = sorted(eligible, key=lambda i: fx.fkeys[i])
        expect = V.legacy_exp_ratio(np.ascontiguousarray(fx.matrix[order][:, :49]))
        self.assertEqual(read("matrix.bin"), np.ascontiguousarray(expect, "<f8").tobytes())
        self.assertEqual(rec.predict_frames[0].astype("<f8").tobytes(), read("matrix.bin"))
        self.assertEqual(read("predictions.bin"), fx.pred_bytes)
        summary = json.loads(read("summary.json"))
        self.assertEqual(summary, rec.summary)
        self.assertEqual(summary["schema"], "full-rebuild-result/1")
        self.assertEqual(summary["status"], "validated_frozen_raw_rebuild")
        self.assertEqual(summary["claims"], {k: False for k in pipeline.CLAIM_KEYS})
        self.assertNotIn("source", summary["inputs"]["files"])  # no feature-cache role at all
        self.assertNotIn("source", pipeline.ROLES)
        for name in files - {"summary.json"}:
            self.assertEqual(summary["outputs"][name], sha(read(name)), name)
            if name.endswith(".json"):
                self.assertEqual(V.dumps_strict(json.loads(read(name))), read(name), name)
        self.assertNotIn("summary.json", summary["outputs"])
        text = read("summary.json").decode()
        self.assertNotIn(self.tmp, text)
        self.assertNotIn("platform", summary["runtime"])
        legacy = summary["baseline_sources"]["legacy_package_hashes"]
        self.assertNotIn(summary["features"]["sha256"], legacy.values())
        self.assertNotIn(summary["model_matrix"]["sha256"], legacy.values())
        rec.load_model.assert_called_once()

    def test_old_package_hashes_not_accepted(self):
        def model_old(o):
            o["contract"]["expected"]["model_matrix_sha256"] = o["package"]["matrix_sha256"]

        def feat_old(o):
            o["contract"]["expected"]["features_sha256"] = o["package"]["artifacts"]["feature_cache_parquet"]
        self.assert_rejected(self.run_fixture(mutate=model_old), "model matrix sha256 differs")
        self.assert_rejected(self.run_fixture(mutate=feat_old), "feature matrix sha256 differs")

    def test_expected_output_hash_mismatch_rejected(self):
        cases = {"features_sha256": ("feature matrix sha256", False),
                 "model_matrix_sha256": ("model matrix sha256", False),
                 "predictions_sha256": ("expected.predictions_sha256", False),
                 "coverage_sha256": ("coverage.json sha256", True),
                 "signals_sha256": ("signals.json sha256", True)}
        for key, (frag, loaded) in cases.items():
            def mut(o, key=key):
                o["contract"]["expected"][key] = "0" * 64
            with self.subTest(key=key):
                self.assert_rejected(self.run_fixture(mutate=mut), frag, model_loaded=loaded)
        # invalid context/catalog are rejected before the model is loaded
        self.assert_rejected(self.run_fixture(mutate=lambda o: o["catalog"]["claims"].update(
            point_in_time_verified=True)), "catalog")

    def test_prediction_mismatch_rejected(self):
        fx = self.require_mods()
        wrong = bytearray(fx.pred_bytes)
        wrong[0:4] = struct.pack("<f", 0.75)
        self.assert_rejected(self.run_fixture(pred_bytes=bytes(wrong)), "prediction <f4 bytes differ",
                             model_loaded=True)

    def test_write_failure_leaves_no_summary(self):
        self.require_mods()
        M = MODS.monthly
        orig = M._write_exclusive

        def failing(path, data):
            if os.path.basename(path) == "signals.json":
                raise OSError("disk full (simulated)")
            return orig(path, data)
        rec = self.run_fixture(extra_patches=[mock.patch.object(M, "_write_exclusive", side_effect=failing)])
        self.assertIsInstance(rec.error, M.MonthlyError)
        self.assertTrue(os.path.isdir(rec.out))
        self.assertFalse(os.path.lexists(os.path.join(rec.out, "summary.json")))
        self.assertFalse(os.path.lexists(os.path.join(rec.out, M.SUMMARY_TMP)))


if __name__ == "__main__":
    unittest.main()
