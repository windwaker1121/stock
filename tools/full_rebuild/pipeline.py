#!/usr/bin/env python3
"""Thin, fail-closed full rebuild: frozen raw CSV -> 115 features -> legacy_gate89 model
matrix -> verified exported-JSON XGBoost predictions -> monthly ranked signals.

Installed layout (fixed; no module path can be passed on the CLI):

    tools/full_rebuild/pipeline.py              (this file)
    tools/full_features/full_features.py
    tools/monthly_offline/monthly.py
    tools/preprocessing_variants/variants.py
    tools/model_replay/replay.py

Order: output target check -> manifest sha256 -> strict manifest JSON -> sha256 of all 8
inputs -> sha256 of all 5 tools -> import the tools from the verified bytes -> small JSON
parsing -> runtime preflight -> CSV parsing -> full_features.rebuild -> model matrix ->
model load -> predictions -> rankings/signals -> write new output dir (summary.json last).

Only temporal_mode 'legacy_replay'. Not point-in-time, not a trading backtest, no training,
no DB, no network, no feature cache read. Top-level imports are standard library only;
numpy/pandas/the dependency modules are imported only after every hash is verified.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import stat
import sys
import types

MANIFEST_SCHEMA = "full-rebuild-input/1"
CONTRACT_SCHEMA = "full-rebuild-contract/1"
CONTRACT_PIPELINE = "frozen_raw_to_monthly_selection"
TEMPORAL_MODE = "legacy_replay"
CATALOG_SCHEMA = "feature-lineage-catalog/1"
RESULT_SCHEMA = "full-rebuild-result/1"
RESULT_STATUS = "validated_frozen_raw_rebuild"

ROLES = ("prices", "revenues", "context", "catalog", "package", "reference", "model", "contract")
BASENAMES = {"prices": "prices.csv", "revenues": "revenues.csv", "context": "context.json",
             "catalog": "catalog.json", "package": "package.json", "reference": "reference.json",
             "model": "model.json", "contract": "contract.json"}
TOOL_NAMES = ("full_features.py", "monthly.py", "variants.py", "replay.py", "pipeline.py")
TOOL_DIRS = {"pipeline.py": "full_rebuild", "full_features.py": "full_features",
             "monthly.py": "monthly_offline", "variants.py": "preprocessing_variants",
             "replay.py": "model_replay"}
# monthly.py does `import replay, variants` at top level -> they must be registered first.
IMPORT_ORDER = (("replay", "replay.py"), ("variants", "variants.py"),
                ("full_features", "full_features.py"), ("monthly", "monthly.py"))

FEATURE_COLUMNS = 115
MODEL_COLUMNS = 49
GATE_COLUMNS = 89
FEATURE_RUNTIME = {"python": "3.11.16", "numpy": "1.26.4", "pandas": "2.2.3", "talib": "0.6.8",
                   "talib_c": "0.6.4 (Oct 20 2025 20:23:51)", "talib_compatibility": 0}
FEATURE_FACTORY = "talib.abstract.Function"
CLAIM_KEYS = ("point_in_time_verified", "cache_provenance_verified", "execution_backtest_performed")
EXPECTED_KEYS = ("feature_shape", "model_shape", "features_sha256", "model_matrix_sha256",
                 "predictions_sha256", "coverage_sha256", "signals_sha256")
CONTRACT_KEYS = ("schema", "pipeline", "temporal_mode", "inference_contract", "feature_runtime",
                 "expected", "claims")
PRICE_COLUMNS = ("stock_id", "date", "open", "close", "high", "low", "volume", "pe", "pn", "dy")
REVENUE_COLUMNS = ("stock_id", "date", "rev")
NA_VALUES = ["\\N"]
MAX_INPUT_BYTES = 4 << 30

SUMMARY_NAME = "summary.json"
LIMITATIONS = [
    "Source execution context remains a candidate; complete model training provenance is not reproduced. "
    "The JSON model and its stored parameters are fixed by hash.",
    "Point-in-time correctness is NOT verified: revenue/price labels are not availability timestamps; "
    "temporal_mode is legacy_replay only and PIT cannot be enabled by flags.",
    "Not a trading backtest: no execution, costs, portfolio construction or performance evaluation.",
    "Fixed frozen snapshot only (hash-pinned CSV/context/catalog); not validated for arbitrary future data.",
    "No clean-environment build or cross-host image transfer was verified; the image is a fixed local image ID.",
]
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_HERE = os.path.dirname(os.path.abspath(__file__))


class PipelineError(Exception):
    """Fail-closed error (CLI exit 2)."""


# ---------------------------------------------------------------- small helpers
def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def check_hex(value, what):
    if type(value) is not str or not _HEX.match(value):
        raise PipelineError(f"{what}: expected 64 lowercase hex characters")
    return value


def _pos_int(value):
    return type(value) is int and value >= 1


def _strict_equal(a, b):
    """Deep equality that also requires identical types (False != 0, 1.0 != 1)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def loads_strict(data, what):
    """Strict JSON: duplicate keys, NaN/Infinity and overflowing floats are rejected."""
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError(f"duplicate key {k!r}")
            out[k] = v
        return out

    def const(name):
        raise ValueError(f"non-finite constant {name}")

    def flt(text):
        v = float(text)
        if not math.isfinite(v):
            raise ValueError("float overflow")
        return v
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=const,
                          parse_float=flt)
    except (UnicodeDecodeError, ValueError) as exc:
        raise PipelineError(f"{what}: invalid strict JSON: {' '.join(str(exc).split())[:160]}") from exc


def read_regular(path, what):
    """Open once with O_NOFOLLOW|O_NONBLOCK, fstat must be a regular file, read all bytes."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PipelineError(f"{what}: cannot open (missing, symlink or unreadable)") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PipelineError(f"{what}: not a regular file")
        if st.st_size > MAX_INPUT_BYTES:
            raise PipelineError(f"{what}: larger than {MAX_INPUT_BYTES} bytes")
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as fh:
            return fh.readall()
    finally:
        os.close(fd)


# ---------------------------------------------------------------- manifest / inputs / tools
def parse_manifest(obj):
    """Exact schema. Returns {'files': {role: (basename, sha)}, 'tools': {name: sha}}."""
    if not isinstance(obj, dict) or set(obj) != {"schema", "files", "tools"}:
        raise PipelineError("manifest: top-level keys must be exactly ['files', 'schema', 'tools']")
    if type(obj["schema"]) is not str or obj["schema"] != MANIFEST_SCHEMA:
        raise PipelineError(f"manifest: schema must be {MANIFEST_SCHEMA!r}")
    files = obj["files"]
    if not isinstance(files, dict) or set(files) != set(ROLES):
        raise PipelineError(f"manifest: files must contain exactly the roles {sorted(ROLES)}")
    out = {}
    for role in ROLES:
        entry = files[role]
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise PipelineError(f"manifest: files.{role} must have exactly ['path', 'sha256']")
        if type(entry["path"]) is not str or entry["path"] != BASENAMES[role]:
            raise PipelineError(f"manifest: files.{role}.path must be the literal basename {BASENAMES[role]!r}")
        out[role] = (BASENAMES[role], check_hex(entry["sha256"], f"manifest files.{role}.sha256"))
    tools = obj["tools"]
    if not isinstance(tools, dict) or set(tools) != set(TOOL_NAMES):
        raise PipelineError(f"manifest: tools must contain exactly {sorted(TOOL_NAMES)}")
    return {"files": out, "tools": {n: check_hex(tools[n], f"manifest tools.{n}") for n in TOOL_NAMES}}


def load_inputs(base_dir, files):
    """Read every input once; verify ALL eight hashes before anything is parsed."""
    blobs = {}
    for role in ROLES:
        name, expected = files[role]
        data = read_regular(os.path.join(base_dir, name), name)
        got = sha256_hex(data)
        if got != expected:
            raise PipelineError(f"{name}: sha256 mismatch (got {got}, expected {expected})")
        blobs[role] = data
    return blobs


def tool_paths(here):
    """Fixed repo layout relative to the directory of pipeline.py (must be .../full_rebuild)."""
    here = os.path.abspath(here)
    if os.path.basename(here) != "full_rebuild":
        raise PipelineError("pipeline.py must be installed as <tools>/full_rebuild/pipeline.py")
    root = os.path.dirname(here)
    return {n: os.path.join(root, TOOL_DIRS[n], n) for n in TOOL_NAMES}


def verify_tools(paths, expected):
    blobs = {}
    for name in TOOL_NAMES:
        data = read_regular(paths[name], f"tool {name}")
        got = sha256_hex(data)
        if got != expected[name]:
            raise PipelineError(f"tool {name}: sha256 mismatch (got {got}, expected {expected[name]})")
        blobs[name] = data
    return blobs


def _exec_module(name, path, data):
    spec = importlib.util.spec_from_loader(name, loader=None, origin=path)
    module = importlib.util.module_from_spec(spec)
    module.__file__ = path
    sys.modules[name] = module  # needed by dataclasses and by `import replay` inside variants
    try:
        exec(compile(data, path, "exec", dont_inherit=True), module.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def import_tools(paths, blobs):
    """Execute the hash-verified bytes (never re-read the files) as fixed module names."""
    mods = {}
    for modname, fname in IMPORT_ORDER:
        mods[modname] = _exec_module(modname, paths[fname], blobs[fname])
    return types.SimpleNamespace(**mods)


def check_output_target(output):
    out = os.path.abspath(output)
    if not os.path.basename(out) or os.path.lexists(out):
        raise PipelineError("output path already exists or is invalid (refusing to overwrite)")
    parent = os.path.dirname(out)
    if os.path.islink(parent) or not os.path.isdir(parent):
        raise PipelineError("output parent directory must already exist (not a symlink)")
    return out


# ---------------------------------------------------------------- contract / catalog
def parse_contract(obj, monthly):
    if not isinstance(obj, dict):
        raise PipelineError("contract: must be a JSON object")
    mode = obj.get("temporal_mode")
    if type(mode) is not str or mode != TEMPORAL_MODE:
        raise PipelineError(f"contract: temporal_mode {mode!r} unsupported; only 'legacy_replay' "
                            "(market/system/PIT need per-feature availability lineage; claims cannot enable it)")
    if set(obj) != set(CONTRACT_KEYS):
        raise PipelineError(f"contract: keys must be exactly {sorted(CONTRACT_KEYS)}")
    if obj["schema"] != CONTRACT_SCHEMA or type(obj["schema"]) is not str:
        raise PipelineError(f"contract: schema must be {CONTRACT_SCHEMA!r}")
    if obj["pipeline"] != CONTRACT_PIPELINE or type(obj["pipeline"]) is not str:
        raise PipelineError(f"contract: pipeline must be {CONTRACT_PIPELINE!r}")
    ic = monthly.validate_contract(obj["inference_contract"])
    fr = obj["feature_runtime"]
    if not _strict_equal(fr, FEATURE_RUNTIME):
        raise PipelineError("contract: feature_runtime differs from the fixed feature runtime (exact type/value)")
    for k in ("python", "numpy", "pandas"):
        if fr[k] != ic["runtime"][k]:
            raise PipelineError(f"contract: feature_runtime.{k} differs from inference_contract.runtime")
    exp = obj["expected"]
    if not isinstance(exp, dict) or set(exp) != set(EXPECTED_KEYS):
        raise PipelineError(f"contract: expected keys must be exactly {sorted(EXPECTED_KEYS)}")
    for key, cols in (("feature_shape", FEATURE_COLUMNS), ("model_shape", MODEL_COLUMNS)):
        shp = exp[key]
        if (type(shp) is not list or len(shp) != 2 or not all(_pos_int(v) for v in shp)
                or shp[1] != cols):
            raise PipelineError(f"contract: expected.{key} must be [positive int, {cols}] (bool rejected)")
    for key in EXPECTED_KEYS[2:]:
        check_hex(exp[key], f"contract expected.{key}")
    claims = obj["claims"]
    if not isinstance(claims, dict) or set(claims) != set(CLAIM_KEYS):
        raise PipelineError(f"contract: claims keys must be exactly {sorted(CLAIM_KEYS)}")
    for key in CLAIM_KEYS:
        if claims[key] is not False:
            raise PipelineError(f"contract: claims.{key} must be the boolean false")
    return {"inference_contract": ic, "feature_runtime": dict(fr), "expected": dict(exp),
            "claims": {k: False for k in CLAIM_KEYS}}


def parse_catalog(obj, info):
    """feature-lineage-catalog/1: only names/lists/claims are checked here; family/talib specs
    are validated by full_features.rebuild. Old metadata such as feature_values_rebuilt is ignored."""
    if not isinstance(obj, dict) or obj.get("schema") != CATALOG_SCHEMA:
        raise PipelineError(f"catalog: schema must be {CATALOG_SCHEMA!r}")
    feats = obj.get("features")
    if type(feats) is not list or len(feats) != FEATURE_COLUMNS:
        raise PipelineError(f"catalog: features must be a list of exactly {FEATURE_COLUMNS} specs")
    names = []
    for spec in feats:
        name = spec.get("name") if isinstance(spec, dict) else None
        if type(name) is not str or not name:
            raise PipelineError("catalog: every feature spec needs a non-empty str name")
        names.append(name)
    if len(set(names)) != len(names):
        raise PipelineError("catalog: feature names must be unique")
    for key, want in (("model_features", info["feature_names"]), ("gate_features", info["gate_features"])):
        if not _strict_equal(obj.get(key), list(want)):
            raise PipelineError(f"catalog: {key} must equal the package list exactly (order included)")
        if not set(want) <= set(names):
            raise PipelineError(f"catalog: {key} not contained in catalog features")
    claims = obj.get("claims")
    if not isinstance(claims, dict) or any(claims.get(k, None) is not False
                                           for k in ("cache_provenance_verified", "point_in_time_verified")):
        raise PipelineError("catalog: claims.cache_provenance_verified/point_in_time_verified must be false")
    return {"features": feats, "names": names}


# ---------------------------------------------------------------- CSV / feature checks
def parse_csv(data, columns, what, pd):
    """Parse verified bytes as-is: no filtering, no sorting, no column reordering."""
    nl = data.find(b"\n")
    header = (data if nl < 0 else data[:nl]).rstrip(b"\r")
    try:
        got = header.decode("utf-8").split(",")
    except UnicodeDecodeError as exc:
        raise PipelineError(f"{what}: header is not UTF-8") from exc
    if got != list(columns):
        raise PipelineError(f"{what}: header must be exactly {','.join(columns)}")
    dtype = {"stock_id": "category", "date": "category"}
    dtype.update({c: "float64" for c in columns[2:]})
    try:
        df = pd.read_csv(io.BytesIO(data), dtype=dtype, float_precision="round_trip", na_values=NA_VALUES)
    except (ValueError, TypeError) as exc:
        raise PipelineError(f"{what}: CSV parse failed ({type(exc).__name__})") from exc
    if list(df.columns) != list(columns) or not isinstance(df.index, pd.RangeIndex):
        raise PipelineError(f"{what}: parsed columns/index differ from header (unknown/extra fields)")
    df["stock_id"] = df["stock_id"].astype(object)
    try:
        # Categorical mapping may retain a categorical dtype when the datetime
        # parser cache is used on many repeated labels. Match the verified loader.
        df["date"] = pd.to_datetime(df["date"].astype(str))
    except (ValueError, TypeError) as exc:
        raise PipelineError(f"{what}: date parse failed ({type(exc).__name__})") from exc
    if str(df["date"].dtype) != "datetime64[ns]":
        raise PipelineError(f"{what}: date must be tz-naive datetime64[ns]")
    for c in columns[2:]:
        if str(df[c].dtype) != "float64":
            raise PipelineError(f"{what}: column {c} is not float64")
    return df


def check_feature_runtime(rt, fixed):
    if not isinstance(rt, dict):
        raise PipelineError("feature report: runtime missing")
    for key, want in fixed.items():
        if not _strict_equal(rt.get(key), want):
            raise PipelineError(f"feature runtime drift: {key}={rt.get(key)!r}, expected {want!r}")
    up = rt.get("talib_unstable_periods")
    if (not isinstance(up, dict) or not up
            or any(type(v) is not int or v != 0 for v in up.values())):
        raise PipelineError("feature runtime: all TA-Lib unstable periods must be int 0")
    if rt.get("indicator_factory") != FEATURE_FACTORY:
        raise PipelineError("feature runtime: indicator factory must be the real TA-Lib abstract API")


def check_feature_result(matrix, raw_keys, names, report, *, ff, variants, np, contract, catalog_names, context):
    """Verify rebuild output. Returns (feature <f8 C-order bytes, [[date, stock_id], ...])."""
    exp = contract["expected"]
    if not isinstance(report, dict):
        raise PipelineError("feature report must be a dict")
    if report.get("schema") != ff.REPORT_SCHEMA or report.get("status") != ff.REPORT_STATUS:
        raise PipelineError("feature report schema/status differ from full_features")
    if not _strict_equal(report.get("claims"), {"point_in_time_verified": False,
                                                "cache_provenance_verified": False}):
        raise PipelineError("feature report claims must be false")
    if report.get("all_requested_features_computed") is not True:
        raise PipelineError("feature report: not all requested features were computed")
    check_feature_runtime(report.get("runtime"), contract["feature_runtime"])
    if (not isinstance(matrix, np.ndarray) or matrix.dtype != np.float64 or not matrix.dtype.isnative
            or matrix.ndim != 2 or list(matrix.shape) != exp["feature_shape"]):
        raise PipelineError(f"feature matrix must be native float64 shape {exp['feature_shape']}")
    if type(names) is not list or names != list(catalog_names):
        raise PipelineError("feature names differ from catalog order")
    try:
        keys = variants.validate_keys(raw_keys, "feature row keys")
    except variants.VariantError as exc:
        raise PipelineError(str(exc)) from exc
    if len(keys) != matrix.shape[0]:
        raise PipelineError("feature row keys not aligned with matrix rows")
    order = [(d, s) for d in context["sample_dates"] for s in context["selected_stocks"]]
    if keys != order:
        raise PipelineError("feature row keys are not date-major in the given selected_stocks order")
    data = np.ascontiguousarray(matrix, dtype="<f8").tobytes()
    if sha256_hex(data) != exp["features_sha256"]:
        raise PipelineError("feature matrix sha256 differs from contract expected.features_sha256")
    return data, [[d, s] for d, s in keys]


def build_feature_frame(matrix, keys, names, pd):
    dates = pd.to_datetime([k[0] for k in keys], format="%Y-%m-%d")
    idx = pd.MultiIndex.from_arrays([[k[1] for k in keys], dates], names=["stock_id", "date"])
    return pd.DataFrame(matrix, index=idx, columns=list(names), copy=True)


def _runtime_versions(variants):
    return variants.runtime_versions()


def _import_xgb():
    import xgboost
    return xgboost


# ---------------------------------------------------------------- main pipeline
def run(manifest, expected_manifest_sha256, output):
    out_path = check_output_target(output)
    expected = check_hex(expected_manifest_sha256, "--expected-manifest-sha256")
    manifest_path = os.path.abspath(manifest)
    mbytes = read_regular(manifest_path, "manifest")
    manifest_sha = sha256_hex(mbytes)
    if manifest_sha != expected:
        raise PipelineError(f"manifest sha256 mismatch (got {manifest_sha}, expected {expected})")
    entries = parse_manifest(loads_strict(mbytes, "manifest"))
    blobs = load_inputs(os.path.dirname(manifest_path), entries["files"])
    paths = tool_paths(_HERE)
    tool_blobs = verify_tools(paths, entries["tools"])
    mods = import_tools(paths, tool_blobs)
    del tool_blobs
    return _run_verified(entries, manifest_sha, blobs, mods, out_path)


def _run_verified(entries, manifest_sha, blobs, mods, out_path):
    import numpy as np
    import pandas as pd
    ff, M, V, R = mods.full_features, mods.monthly, mods.variants, mods.replay
    sha = {r: entries["files"][r][1] for r in ROLES}

    # 1. small JSON (all hashes already verified).
    contract = parse_contract(loads_strict(blobs.pop("contract"), "contract.json"), M)
    ic, exp = contract["inference_contract"], contract["expected"]
    pkg = loads_strict(blobs.pop("package"), "package.json")
    info = M.parse_package_strict(pkg)
    ref = V.parse_reference(loads_strict(blobs.pop("reference"), "reference.json"), info, sha["package"])
    if ref["hashes"]["exported_json"] != sha["model"]:
        raise PipelineError("reference hashes.exported_json != manifest model sha256")
    if not _strict_equal(ref["execution"].get("iteration_range"), ic["iteration_range"]):
        raise PipelineError("reference iteration_range differs from inference contract")
    if ref["predictions_sha256"] != exp["predictions_sha256"]:
        raise PipelineError("reference prediction bytes sha256 != contract expected.predictions_sha256")
    if exp["model_shape"] != info["shape"]:
        raise PipelineError("contract expected.model_shape differs from package shape")
    fn, gf = list(info["feature_names"]), list(info["gate_features"])
    if len(fn) != MODEL_COLUMNS or len(gf) != GATE_COLUMNS:
        raise PipelineError("package feature/gate lists must be 49/89")
    catalog = parse_catalog(loads_strict(blobs.pop("catalog"), "catalog.json"), info)
    context = loads_strict(blobs.pop("context"), "context.json")

    # 2. runtime preflight (fixed versions + single-thread env).
    runtime = _runtime_versions(V)
    M.check_runtime(runtime, ic)

    # 3. CSV -> DataFrames, exactly as given.
    if tuple(ff.PRICE_COLUMNS) != PRICE_COLUMNS or tuple(ff.REVENUE_COLUMNS) != REVENUE_COLUMNS:
        raise PipelineError("full_features column constants differ from the pipeline schema")
    prices = parse_csv(blobs.pop("prices"), PRICE_COLUMNS, "prices.csv", pd)
    revenues = parse_csv(blobs.pop("revenues"), REVENUE_COLUMNS, "revenues.csv", pd)

    # 4. all 115 features from raw inputs.
    matrix, raw_keys, names, report = ff.rebuild(prices, revenues, context, catalog["features"])
    del prices, revenues
    feature_bytes, fkeys = check_feature_result(matrix, raw_keys, names, report, ff=ff, variants=V, np=np,
                                                contract=contract, catalog_names=catalog["names"],
                                                context=context)
    df = build_feature_frame(matrix, fkeys, names, pd)
    del matrix

    # 5. coverage + legacy_gate89 model matrix, accepted against the contract (not the old package hash).
    V.validate_source(df, sorted(set(fn) | set(gf)))
    coverage, eligible = M.compute_coverage(df, gf)
    keys, mm = V.build_variant(df, V.BASELINE, fn, gf)
    del df
    M.reconcile_coverage(coverage, eligible, keys, mm)
    if list(mm.shape) != exp["model_shape"]:
        raise PipelineError(f"model matrix shape {list(mm.shape)} != contract {exp['model_shape']}")
    if keys != info["row_keys"]:
        raise PipelineError("model matrix row keys differ from package/reference row keys")
    mm_bytes = np.ascontiguousarray(mm, dtype="<f8").tobytes()
    if sha256_hex(mm_bytes) != exp["model_matrix_sha256"]:
        raise PipelineError("model matrix sha256 differs from contract expected.model_matrix_sha256")

    # 6. model only after everything above passed.
    xgb = _import_xgb()
    model, execution = V.load_model(blobs.pop("model"), pkg, R, xgb)
    M.check_execution(execution, ic)
    pred_bytes, preds = V.predict(model, mm, fn, R, xgb)
    pred_bytes = bytes(pred_bytes)
    if pred_bytes != ref["prediction_bytes"] or sha256_hex(pred_bytes) != exp["predictions_sha256"]:
        raise PipelineError("prediction <f4 bytes differ from reference / contract expected.predictions_sha256")
    rankings = M.compute_rankings(keys, preds)
    ref_preds = np.frombuffer(ref["prediction_bytes"], dtype="<f4")
    if V.dumps_strict(M.compute_rankings(keys, ref_preds)) != V.dumps_strict(rankings):
        raise PipelineError("rankings differ from rankings recomputed from reference predictions")
    M.cross_check_replay(keys, ref_preds, rankings)
    signals = M.build_signals(coverage, rankings)
    coverage_bytes, signals_bytes = V.dumps_strict(coverage), V.dumps_strict(signals)
    if sha256_hex(coverage_bytes) != exp["coverage_sha256"]:
        raise PipelineError("coverage.json sha256 differs from contract expected.coverage_sha256")
    if sha256_hex(signals_bytes) != exp["signals_sha256"]:
        raise PipelineError("signals.json sha256 differs from contract expected.signals_sha256")

    # 7. serialize everything, then create the NEW dir; summary.json is published last.
    payloads = [("features.f64.bin", feature_bytes), ("feature_keys.json", V.dumps_strict(fkeys)),
                ("feature_names.json", V.dumps_strict(list(names))),
                ("feature-report.json", V.dumps_strict(report)), ("matrix.bin", mm_bytes),
                ("row_keys.json", V.dumps_strict(keys)), ("predictions.bin", pred_bytes),
                ("coverage.json", coverage_bytes), ("signals.json", signals_bytes)]
    ranked = sum(1 for m in signals["months"] if m["status"] == M.STATUS_RANKED)
    feature_rt = {k: report["runtime"][k] for k in FEATURE_RUNTIME}
    summary = {
        "schema": RESULT_SCHEMA,
        "status": RESULT_STATUS,
        "scope": ("frozen raw CSV (prices/revenues) -> full_features.rebuild (115 features) -> legacy_gate89 "
                  "model matrix -> verified exported-JSON XGBoost predictions -> monthly ranked signals; "
                  "legacy_replay only; not trading/backtest/PIT/training"),
        "temporal_mode": TEMPORAL_MODE,
        "label_field": M.LABEL_FIELD,
        "inputs": {"manifest_sha256": manifest_sha,
                   "files": {r: {"path": entries["files"][r][0], "sha256": sha[r]} for r in ROLES}},
        "tools_sha256": dict(entries["tools"]),
        "runtime": {k: v for k, v in runtime.items() if k != "platform"},
        "feature_runtime": dict(feature_rt, talib_unstable_periods_all_zero=True,
                                indicator_factory=FEATURE_FACTORY),
        "inference_contract": ic,
        "inference_contract_note": ("accepted monthly inference sub-contract (its pipeline label names the "
                                    "old feature cache); this run reads NO feature cache - all 115 feature "
                                    "columns come from full_features.rebuild on the raw CSV"),
        "features": {"file": "features.f64.bin", "dtype": "<f8", "order": "C", "shape": list(exp["feature_shape"]),
                     "sha256": sha256_hex(feature_bytes), "keys_file": "feature_keys.json",
                     "names_file": "feature_names.json", "report_file": "feature-report.json",
                     "row_order": "sample_date_major_selected_stock_minor"},
        "model_matrix": {"file": "matrix.bin", "dtype": "<f8", "order": "C", "shape": list(mm.shape),
                         "sha256": sha256_hex(mm_bytes), "row_keys_file": "row_keys.json",
                         "variant": V.BASELINE, "preprocessing_id": M.PREPROCESSING_ID,
                         "model_features": len(fn), "gate_features": len(gf)},
        "model": {"exported_json_sha256": sha["model"], "pickle_deserialized": False,
                  "model_rounds": ic["model_rounds"], "iteration_range": ic["iteration_range"]},
        "execution": {"iteration_range": execution["iteration_range"], "model_rounds": execution["model_rounds"],
                      "prepare_execution": execution["prepare_execution"]},
        "predictions": {"file": "predictions.bin", "dtype": "<f4", "count": len(keys),
                        "sha256": sha256_hex(pred_bytes)},
        "coverage_totals": coverage["totals"],
        "coverage_sha256": sha256_hex(coverage_bytes),
        "signals_sha256": sha256_hex(signals_bytes),
        "signals_overview": {"months": len(signals["months"]), "months_ranked": ranked,
                             "months_no_signal_gate_empty": len(signals["months"]) - ranked},
        "claims": {k: False for k in CLAIM_KEYS},
        "baseline_sources": {
            "acceptance": "contract.json expected.* (fixed from the independent new reference); "
                          "prediction bytes also equal reference.json",
            "legacy_package_hashes": {"feature_cache_parquet": info["source_sha256"],
                                      "matrix_sha256": info["matrix_sha256"]},
            "legacy_package_note": ("package.json still carries the old feature-cache source hash and the old "
                                    "model-matrix hash; they are NOT the source of this run and are NOT used to "
                                    "accept the rebuilt CSV-derived feature or model matrices"),
        },
        "checks": {"manifest_sha256_before_parse": True, "inputs_sha256_before_parse": True,
                   "tools_sha256_before_import": True, "contract_exact": True, "catalog_lists_match_package": True,
                   "feature_runtime_exact": True, "feature_matrix_matches_contract": True,
                   "model_matrix_matches_contract": True, "coverage_reconciled": True,
                   "model_loaded_after_all_matrix_checks": True, "single_thread_cpu_execution": True,
                   "prediction_bytes_match_reference_and_contract": True,
                   "rankings_match_replay_per_date": True, "coverage_signals_match_contract": True},
        "outputs": {name: sha256_hex(data) for name, data in payloads},
        "limitations": LIMITATIONS,
    }
    summary_bytes = V.dumps_strict(summary)
    M.write_outputs(out_path, payloads, summary_bytes)
    return summary


def _short(exc):
    msg = getattr(exc, "message", None) or str(exc)
    return " ".join(f"{type(exc).__name__}: {msg}".split())[:300]


def main(argv=None):
    p = argparse.ArgumentParser(description="Frozen raw CSV -> monthly signals full rebuild (legacy_replay only).")
    p.add_argument("--manifest", required=True)
    p.add_argument("--expected-manifest-sha256", required=True)
    p.add_argument("--output", required=True, help="NEW output directory (parent must exist)")
    args = p.parse_args(argv)
    try:
        summary = run(args.manifest, args.expected_manifest_sha256, args.output)
    except Exception as exc:  # BaseException (KeyboardInterrupt/SystemExit) is never swallowed
        print(f"FAILED (fail-closed): {_short(exc)}", file=sys.stderr)
        return 2
    print(json.dumps({"status": summary["status"], "summary": SUMMARY_NAME,
                      "outputs": sorted(summary["outputs"])}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
