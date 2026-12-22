#!/usr/bin/env python3
"""Offline monthly signal rebuild (single entry point, fail closed).

frozen feature Parquet -> legacy preprocessing (legacy_gate89, via variants.py)
-> verified exported-JSON XGBoost prediction (via variants/replay) -> monthly
ranked signals keyed by ``legacy_label_date``.

NOT in scope: trading, execution, backtest, point-in-time (PIT) verification,
training. No network, no Git, no pickle deserialization, no fallback
preprocessing. variants.py / replay.py are imported and used unchanged.
See README.md.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import sys

import numpy as np

import replay
import variants

MANIFEST_SCHEMA = "monthly-offline-input/1"
ROLES = ("contract", "package", "reference", "model", "source")
BASENAMES = {"contract": "contract.json", "package": "package.json", "reference": "reference.json",
             "model": "model.json", "source": "source.parquet"}
PREPROCESSING_ID = "v3-exp-ratio-f64-gate89-model49-v1"
SUPPORTED_TEMPORAL_MODE = "legacy_replay"
PIT_MODES = ("market", "system")
THREAD_ENV = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")
EXPECTED_CONTRACT = {
    "schema": "monthly-offline-contract/1",
    "pipeline": "frozen_feature_cache_to_monthly_selection",
    "temporal_mode": "legacy_replay",
    "preprocessing_id": PREPROCESSING_ID,
    "matrix_dtype": "<f8",
    "nan_policy": "allow",
    "model_rounds": 166,
    "iteration_range": [0, 166],
    "selection_rule": "score_gte_second_highest_include_all_ties",
    "rank_rule": "score_desc_stock_id_asc",
    "runtime": {"python": "3.11.16", "numpy": "1.26.4", "pandas": "2.2.3", "pyarrow": "17.0.0",
                "xgboost": "2.1.4", "sklearn": "1.5.2"},
}
LABEL_FIELD = "legacy_label_date"
STATUS_RANKED = "ranked"
STATUS_GATE_EMPTY = "no_signal_gate_empty"
OUTPUT_FILES = ("matrix.bin", "predictions.bin", "coverage.json", "signals.json")
SUMMARY_NAME = "summary.json"
SUMMARY_TMP = ".summary.json.partial"
LINEAGE_MESSAGE = (
    "unavailable_feature_lineage: temporal_mode {mode!r} (point-in-time) requires per-feature "
    "historical revision availability (an as-of availability record for every gate/model feature "
    "value); general monthly-revenue release fixtures are not sufficient. Only 'legacy_replay' is "
    "supported in v1; pit_verified=false. Refusing before model load and before any output.")
LIMITATIONS = {
    "pit_verified": False,
    "temporal_mode": SUPPORTED_TEMPORAL_MODE,
    "training_provenance_complete": False,
    "execution_backtest_performed": False,
    "notes": [
        "legacy_replay only: label dates are legacy_label_date taken from the frozen feature cache; "
        "they are not decision timestamps, execution dates or trade dates, and no such timestamps are produced.",
        "Point-in-time correctness is NOT verified: per-feature historical revision availability is not "
        "available; strict PIT cannot be enabled by asserting flags.",
        "Training provenance incomplete: trial625 parameters are known to match, but the exact source data / "
        "training preprocessing chain is not reproduced or verified.",
        "No trading, execution, cost model, portfolio construction or backtest was performed.",
    ],
}
_HEX = re.compile(r"[0-9a-f]{64}\Z")


class MonthlyError(Exception):
    """Fail-closed error (CLI exit 2)."""


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def _check_hex(value, what):
    if type(value) is not str or not _HEX.match(value):
        raise MonthlyError(f"{what}: expected 64 lowercase hex characters")
    return value


def _strict_equal(a, b):
    """Deep equality that also requires identical types (rejects True == 1, 166.0 == 166)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


# ---------------------------------------------------------------- input I/O
def _read_regular(path, what):
    """Read a regular (non-symlink) file exactly once into bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MonthlyError(f"{what}: cannot open (missing, symlink or unreadable): {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MonthlyError(f"{what}: not a regular file")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def parse_manifest(obj):
    """Exact manifest schema; returns {role: (basename, sha256)}."""
    if not isinstance(obj, dict) or set(obj) != {"schema", "files"}:
        raise MonthlyError("manifest: top-level keys must be exactly ['schema', 'files']")
    if type(obj["schema"]) is not str or obj["schema"] != MANIFEST_SCHEMA:
        raise MonthlyError(f"manifest: schema must be {MANIFEST_SCHEMA!r}")
    files = obj["files"]
    if not isinstance(files, dict) or set(files) != set(ROLES):
        raise MonthlyError(f"manifest: files must contain exactly {list(ROLES)}")
    out = {}
    for role in ROLES:
        entry = files[role]
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise MonthlyError(f"manifest: files.{role} must have exactly ['path', 'sha256']")
        if type(entry["path"]) is not str or entry["path"] != BASENAMES[role]:
            raise MonthlyError(f"manifest: files.{role}.path must be the literal basename {BASENAMES[role]!r}")
        out[role] = (BASENAMES[role], _check_hex(entry["sha256"], f"manifest files.{role}.sha256"))
    return out


def load_manifest(path, expected_sha):
    """Read once, verify sha256 BEFORE strict JSON parsing."""
    expected_sha = _check_hex(expected_sha, "--expected-manifest-sha256")
    data = _read_regular(path, "manifest")
    got = sha256_hex(data)
    if got != expected_sha:
        raise MonthlyError(f"manifest sha256 mismatch: got {got}, expected {expected_sha}")
    return parse_manifest(variants.loads_strict(data)), got


def read_inputs(base_dir, entries):
    """Read each input once and verify ALL hashes before anything is parsed."""
    blobs = {}
    for role in ROLES:
        name, expected = entries[role]
        data = _read_regular(os.path.join(base_dir, name), name)
        got = sha256_hex(data)
        if got != expected:
            raise MonthlyError(f"{name}: sha256 mismatch: got {got}, expected {expected}")
        blobs[role] = data
    return blobs


# ---------------------------------------------------------------- contract / package / runtime
def validate_contract(obj):
    if not isinstance(obj, dict):
        raise MonthlyError("contract: must be a JSON object")
    mode = obj.get("temporal_mode")
    if type(mode) is str and mode in PIT_MODES:
        raise MonthlyError(LINEAGE_MESSAGE.format(mode=mode))
    if type(mode) is not str or mode != SUPPORTED_TEMPORAL_MODE:
        raise MonthlyError(f"contract: unsupported temporal_mode {mode!r}; only 'legacy_replay' is supported "
                           "(no approximate or unknown modes)")
    if set(obj) != set(EXPECTED_CONTRACT):
        extra, missing = sorted(set(obj) - set(EXPECTED_CONTRACT)), sorted(set(EXPECTED_CONTRACT) - set(obj))
        raise MonthlyError(f"contract: keys differ from supported contract (extra={extra}, missing={missing})")
    for key, want in EXPECTED_CONTRACT.items():
        if not _strict_equal(obj[key], want):
            raise MonthlyError(f"contract: field {key!r} differs from the supported contract (exact type/value)")
    return json.loads(json.dumps(obj))


def parse_package_strict(pkg):
    info = variants.parse_package(pkg)
    pid = pkg.get("preprocessing_id")
    if type(pid) is not str or pid != PREPROCESSING_ID:
        raise MonthlyError(f"package: preprocessing_id must be exactly {PREPROCESSING_ID!r}, got {pid!r}")
    return info


def _runtime_versions():
    return variants.runtime_versions()


def check_runtime(rt, contract):
    if not isinstance(rt, dict):
        raise MonthlyError("runtime: versions unavailable")
    want = contract["runtime"]
    drift = {k: {"expected": want[k], "actual": rt.get(k)} for k in want if rt.get(k) != want[k]}
    if drift:
        raise MonthlyError(f"runtime drift vs contract runtime: {drift}")
    env = rt.get("env")
    if env != {k: "1" for k in THREAD_ENV}:
        raise MonthlyError(f"runtime: {', '.join(THREAD_ENV)} must all be '1', got {env!r}")


def check_execution(execution, contract):
    rng, rounds = contract["iteration_range"], contract["model_rounds"]
    if not isinstance(execution, dict):
        raise MonthlyError("execution: invalid load_model result")
    if not _strict_equal(execution.get("iteration_range"), rng) or not _strict_equal(execution.get("model_rounds"), rounds):
        raise MonthlyError("execution: iteration_range/model_rounds differ from contract")
    pe = execution.get("prepare_execution")
    if not isinstance(pe, dict) or not _strict_equal(pe.get("iteration_range"), rng):
        raise MonthlyError("execution: prepared iteration_range differs from contract")
    bp = pe.get("booster_params")
    eff = pe.get("effective_cpu_controls")
    if (not _strict_equal(pe.get("n_jobs"), 1) or not _strict_equal(pe.get("dmatrix_nthread"), 1)
            or not isinstance(bp, dict) or not _strict_equal(bp.get("nthread"), 1) or bp.get("device") != "cpu"
            or not isinstance(eff, dict) or not _strict_equal(eff.get("wrapper_n_jobs"), 1)):
        raise MonthlyError("execution: single-thread CPU controls not effective")


def _decode_parquet(data):
    import pandas as pd
    return pd.read_parquet(io.BytesIO(data))


def _import_xgb():
    import xgboost
    return xgboost


# ---------------------------------------------------------------- coverage
def _validate_keys(keys, what):
    try:
        return variants.validate_keys(keys, what)
    except variants.VariantError as exc:
        raise MonthlyError(str(exc)) from exc


def compute_coverage(df, gate_columns):
    """Per legacy_label_date coverage of the gate. Returns (coverage, sorted eligible keys).

    Rules: non-empty; every unique source date reported (sorted); at most one distinct
    label date per YYYY-MM; a date with exactly one eligible row is rejected; a date with
    zero eligible rows is kept with status no_signal_gate_empty.
    """
    import pandas as pd
    if not isinstance(df, pd.DataFrame):
        raise MonthlyError("coverage: source is not a DataFrame")
    if df.shape[0] == 0:
        raise MonthlyError("coverage: source has no rows (empty source rejected)")
    idx = df.index
    if not isinstance(idx, pd.MultiIndex) or list(idx.names) != ["stock_id", "date"]:
        raise MonthlyError("coverage: index must be MultiIndex ['stock_id', 'date']")
    cols = list(gate_columns)
    if not cols or len(set(cols)) != len(cols) or not all(isinstance(c, str) and c for c in cols):
        raise MonthlyError("coverage: gate columns must be unique non-empty strings")
    if not df.columns.is_unique:
        raise MonthlyError("coverage: duplicate source columns")
    present = set(df.columns)
    absent = [c for c in cols if c not in present]
    if absent:
        raise MonthlyError(f"coverage: gate columns missing from source: {absent[:5]}")
    level = idx.get_level_values("date")
    if not isinstance(level, pd.DatetimeIndex) or level.tz is not None or level.hasnans:
        raise MonthlyError("coverage: date must be tz-naive timestamps without NaT")
    if not bool((level == level.normalize()).all()):
        raise MonthlyError("coverage: dates must be midnight timestamps")
    dates = [str(d) for d in level.strftime("%Y-%m-%d")]
    keys = _validate_keys(list(zip(dates, list(idx.get_level_values("stock_id")))), "source keys")
    nan = np.isnan(df.loc[:, cols].to_numpy(dtype=np.float64, copy=True))
    eligible = ~nan.any(axis=1)
    by_date = {}
    for i, (d, _) in enumerate(keys):
        by_date.setdefault(d, []).append(i)
    by_month = {}
    for d in sorted(by_date):
        by_month.setdefault(d[:7], []).append(d)
    for month, ds in sorted(by_month.items()):
        if len(ds) > 1:
            raise MonthlyError(f"coverage: month {month} has {len(ds)} distinct {LABEL_FIELD} values {ds}; "
                               "at most one per month is supported")
    entries = []
    for d in sorted(by_date):
        rows = np.asarray(by_date[d], dtype=np.intp)
        n_el = int(eligible[rows].sum())
        if n_el == 1:
            raise MonthlyError(f"coverage: {LABEL_FIELD} {d} has exactly 1 eligible row; >= 2 are required "
                               "(the selection threshold is the second-highest score)")
        entries.append({LABEL_FIELD: d, "month": d[:7], "raw_rows": int(rows.size), "eligible_rows": n_el,
                        "excluded_rows": int(rows.size) - n_el,
                        "status": STATUS_GATE_EMPTY if n_el == 0 else "eligible_for_ranking",
                        "missing_by_gate_column": {c: int(nan[rows, j].sum()) for j, c in enumerate(cols)}})
    eligible_keys = sorted(k for k, e in zip(keys, eligible) if e)
    coverage = {
        "schema": "monthly-offline-coverage/1", "label_field": LABEL_FIELD,
        "gate_rule": "row eligible iff no NaN in any gate column (checked before transform)",
        "gate_columns": cols,
        "missing_counts_note": "missing_by_gate_column counts overlap across columns; do not sum them as excluded rows",
        "totals": {"dates": len(entries), "months": len(by_month), "raw_rows": len(keys),
                   "eligible_rows": len(eligible_keys), "excluded_rows": len(keys) - len(eligible_keys),
                   "dates_no_signal_gate_empty": sum(1 for e in entries if e["eligible_rows"] == 0)},
        "dates": entries,
    }
    return coverage, eligible_keys


def reconcile_coverage(coverage, eligible_keys, keys, matrix):
    if [list(k) for k in eligible_keys] != [list(k) for k in keys]:
        raise MonthlyError("coverage eligible keys differ from baseline matrix row keys")
    if len(keys) != matrix.shape[0] or coverage["totals"]["eligible_rows"] != matrix.shape[0]:
        raise MonthlyError("coverage eligible row count differs from matrix rows")
    counts = {}
    for d, _ in keys:
        counts[d] = counts.get(d, 0) + 1
    for e in coverage["dates"]:
        if counts.get(e[LABEL_FIELD], 0) != e["eligible_rows"]:
            raise MonthlyError(f"coverage eligible count for {e[LABEL_FIELD]} differs from matrix")
    if set(counts) - {e[LABEL_FIELD] for e in coverage["dates"]}:
        raise MonthlyError("matrix contains dates not present in coverage")


# ---------------------------------------------------------------- rankings
def _exact_f32_scores(scores, n):
    if isinstance(scores, np.ndarray):
        if scores.dtype.kind != "f":
            raise MonthlyError(f"scores dtype {scores.dtype} rejected (floating only; bool/int rejected)")
        arr = scores
    else:
        if isinstance(scores, (str, bytes, dict)):
            raise MonthlyError("scores must be a sequence of floats")
        vals = list(scores)
        for v in vals:
            if isinstance(v, (bool, np.bool_)) or not isinstance(v, (float, np.floating)):
                raise MonthlyError(f"score {v!r} rejected (floating only; bool/int rejected)")
        arr = np.asarray(vals, dtype=np.float64)
    try:
        return variants.as_f32_scores(arr, n, "scores")
    except variants.VariantError as exc:
        raise MonthlyError(str(exc)) from exc


def compute_rankings(keys, scores):
    """Per label date: rank by score desc then stock_id asc; select every score >= rank-2 score."""
    k = _validate_keys(keys, "ranking keys")
    if not k:
        raise MonthlyError("rankings: no rows")
    s = _exact_f32_scores(scores, len(k))
    groups = {}
    for i in sorted(range(len(k)), key=lambda j: k[j]):
        groups.setdefault(k[i][0], []).append((k[i][1], float(s[i])))
    out, months = [], {}
    for d in sorted(groups):
        if d[:7] in months:
            raise MonthlyError(f"rankings: month {d[:7]} has more than one {LABEL_FIELD}")
        months[d[:7]] = d
        items = groups[d]
        if len(items) < 2:
            raise MonthlyError(f"rankings: {LABEL_FIELD} {d} has {len(items)} row(s); >= 2 required")
        ranked = sorted(items, key=lambda t: (-t[1], t[0]))
        threshold = ranked[1][1]
        gap = (ranked[1][1] - ranked[2][1]) + 0.0 if len(ranked) >= 3 else None  # + 0.0 normalises -0.0
        rows = [{"stock_id": sid, "rank": r, "score": v, "selected": v >= threshold}
                for r, (sid, v) in enumerate(ranked, 1)]
        out.append({"month": d[:7], LABEL_FIELD: d, "eligible_rows": len(rows), "threshold": threshold,
                    "second_third_gap": gap,
                    "selected_stock_ids": [r["stock_id"] for r in rows if r["selected"]], "ranked": rows})
    return out


def cross_check_replay(keys, scores, rankings):
    """Independent cross-check against replay.per_date (fields inspected: date, threshold,
    selected (sorted by stock), gap_2nd_3rd, rank_order)."""
    ref = replay.per_date([tuple(k) for k in keys], [float(x) for x in scores])
    by = {e["date"]: e for e in ref}
    if set(by) != {r[LABEL_FIELD] for r in rankings} or len(by) != len(rankings):
        raise MonthlyError("rankings dates differ from replay.per_date")
    for r in rankings:
        e = by[r[LABEL_FIELD]]
        gap = e["gap_2nd_3rd"]
        if (e["rank_order"] != [x["stock_id"] for x in r["ranked"]]
                or e["selected"] != sorted(r["selected_stock_ids"]) or e["threshold"] != r["threshold"]
                or (gap is None) != (r["second_third_gap"] is None)
                or (gap is not None and gap != r["second_third_gap"])):
            raise MonthlyError(f"rankings for {r[LABEL_FIELD]} differ from replay.per_date")


def build_signals(coverage, rankings):
    by = {r[LABEL_FIELD]: r for r in rankings}
    months = []
    for e in coverage["dates"]:
        d = e[LABEL_FIELD]
        if e["eligible_rows"] == 0:
            if d in by:
                raise MonthlyError(f"signals: gate-empty date {d} has rankings")
            months.append({"month": e["month"], LABEL_FIELD: d, "status": STATUS_GATE_EMPTY, "eligible_rows": 0,
                           "threshold": None, "second_third_gap": None, "selected_stock_ids": [], "ranked": []})
            continue
        r = by.pop(d, None)
        if r is None or r["eligible_rows"] != e["eligible_rows"]:
            raise MonthlyError(f"signals: rankings for {d} do not reconcile with coverage")
        months.append({"month": r["month"], LABEL_FIELD: d, "status": STATUS_RANKED,
                       "eligible_rows": r["eligible_rows"], "threshold": r["threshold"],
                       "second_third_gap": r["second_third_gap"], "selected_stock_ids": r["selected_stock_ids"],
                       "ranked": r["ranked"]})
    if by:
        raise MonthlyError(f"signals: rankings for dates absent from coverage: {sorted(by)[:3]}")
    return {"schema": "monthly-offline-signals/1", "label_field": LABEL_FIELD,
            "selection_rule": EXPECTED_CONTRACT["selection_rule"], "rank_rule": EXPECTED_CONTRACT["rank_rule"],
            "selection_rule_text": variants.SELECTION_RULE, "rank_rule_text": variants.RANK_RULE,
            "months": months}


# ---------------------------------------------------------------- output
def _write_exclusive(path, data):
    with open(path, "xb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _publish(tmp, final):
    if os.path.lexists(final):
        raise MonthlyError("summary.json appeared unexpectedly")
    os.rename(tmp, final)


def _discard(path):
    try:
        if os.path.lexists(path):
            os.unlink(path)
    except OSError:
        pass


def write_outputs(output, payloads, summary_bytes):
    """Create NEW dir, write payloads ('xb'), then publish summary.json atomically last."""
    path = variants.create_output_dir(output)
    tmp, final = os.path.join(path, SUMMARY_TMP), os.path.join(path, SUMMARY_NAME)
    try:
        for name, data in payloads:
            _write_exclusive(os.path.join(path, name), data)
        _write_exclusive(tmp, summary_bytes)
        _publish(tmp, final)
    except BaseException as exc:
        _discard(tmp)  # never leave a (partial) completion marker
        if not isinstance(exc, Exception):
            raise
        raise MonthlyError(f"output write failed; directory left incomplete without summary.json: {exc}") from exc
    try:
        dfd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    return path


def _tool_code_hashes():
    out = {}
    for name, path in (("monthly.py", os.path.abspath(__file__)), ("variants.py", variants.__file__),
                       ("replay.py", replay.__file__)):
        out[name] = sha256_hex(_read_regular(path, name))
    return out


def _canonical_json(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


# ---------------------------------------------------------------- main pipeline
def run(args):
    output = os.path.abspath(args.output)
    if os.path.lexists(output):
        raise MonthlyError("output path already exists (refusing to overwrite)")
    if not os.path.isdir(os.path.dirname(output)):
        raise MonthlyError("output parent directory does not exist")
    manifest_path = os.path.abspath(args.manifest)

    # 1. manifest hash -> strict parse; 2. all input hashes before any parse.
    entries, manifest_sha = load_manifest(manifest_path, args.expected_manifest_sha256)
    blobs = read_inputs(os.path.dirname(manifest_path), entries)

    # 3. parse / validate JSON inputs (no model, no parquet yet).
    contract = validate_contract(variants.loads_strict(blobs["contract"]))
    pkg = variants.loads_strict(blobs["package"])
    info = parse_package_strict(pkg)
    pkg_sha = entries["package"][1]
    ref = variants.parse_reference(variants.loads_strict(blobs["reference"]), info, pkg_sha)
    if info["source_sha256"] != entries["source"][1]:
        raise MonthlyError("package artifacts.feature_cache_parquet != manifest source sha256")
    if ref["hashes"]["exported_json"] != entries["model"][1]:
        raise MonthlyError("reference hashes.exported_json != manifest model sha256")
    if not _strict_equal(ref["execution"].get("iteration_range"), contract["iteration_range"]):
        raise MonthlyError("reference iteration_range differs from contract")

    # 4. runtime preflight.
    runtime = _runtime_versions()
    check_runtime(runtime, contract)

    # 5. decode verified source bytes, rebuild baseline only, verify, coverage.
    df = _decode_parquet(blobs["source"])
    if getattr(df, "shape", (0,))[0] == 0:
        raise MonthlyError("source parquet has no rows (empty source rejected)")
    fn, gf = info["feature_names"], info["gate_features"]
    variants.validate_source(df, sorted(set(fn) | set(gf)))
    coverage, eligible_keys = compute_coverage(df, gf)
    keys, matrix = variants.build_variant(df, variants.BASELINE, fn, gf)
    variants.verify_baseline(keys, matrix, info, ref["hashes"]["matrix"])
    reconcile_coverage(coverage, eligible_keys, keys, matrix)

    # 6. model load (verified JSON bytes, CPU single thread) and prediction.
    xgb = _import_xgb()
    model, execution = variants.load_model(blobs["model"], pkg, replay, xgb)
    check_execution(execution, contract)
    pred_bytes, preds = variants.predict(model, matrix, fn, replay, xgb)
    if bytes(pred_bytes) != ref["prediction_bytes"]:
        raise MonthlyError("prediction <f4 bytes differ from reference prediction bytes")

    # 7. rankings, verified against reference predictions and replay.per_date.
    rankings = compute_rankings(keys, preds)
    ref_preds = np.frombuffer(ref["prediction_bytes"], dtype="<f4")
    if _canonical_json(compute_rankings(keys, ref_preds)) != _canonical_json(rankings):
        raise MonthlyError("rankings differ from rankings recomputed from reference predictions")
    cross_check_replay(keys, ref_preds, rankings)
    signals = build_signals(coverage, rankings)

    # 8. serialize everything before creating the output directory.
    matrix_bytes = np.ascontiguousarray(matrix, dtype="<f8").tobytes()
    payloads = [("matrix.bin", matrix_bytes), ("predictions.bin", bytes(pred_bytes)),
                ("coverage.json", variants.dumps_strict(coverage)), ("signals.json", variants.dumps_strict(signals))]
    ranked_months = [m for m in signals["months"] if m["status"] == STATUS_RANKED]
    summary = {
        "schema": "monthly-offline-summary/1",
        "status": "successful",
        "scope": "frozen feature Parquet -> legacy preprocessing (legacy_gate89) -> verified JSON model "
                 "prediction -> monthly ranked signals; not trading/backtest/PIT/training",
        "label_field": LABEL_FIELD,
        "limitations": LIMITATIONS,
        "inputs": {"manifest_sha256": manifest_sha,
                   "files": {r: {"path": entries[r][0], "sha256": entries[r][1]} for r in ROLES}},
        "tool_code_sha256": _tool_code_hashes(),
        "contract": contract,
        "feature_names": fn,
        "gate_features": gf,
        "matrix": {"file": "matrix.bin", "dtype": "<f8", "order": "C", "shape": list(matrix.shape),
                   "sha256": sha256_hex(matrix_bytes), "row_count": len(keys),
                   "row_keys_sha256": sha256_hex(_canonical_json([list(k) for k in keys])),
                   "row_keys_hash_rule": "sha256 of compact JSON [[date, stock_id], ...] (separators ',' ':')"},
        "preprocessing": {"preprocessing_id": PREPROCESSING_ID,
                          "variant_config": variants.variant_config(variants.BASELINE, fn, gf)},
        "runtime": runtime,
        "execution": execution,
        "model": {"source_pickle_sha256": info["active_model_sha256"], "exported_json_sha256": entries["model"][1],
                  "loader": "variants.load_model: xgboost.XGBRegressor().load_model(bytearray(verified_bytes))",
                  "pickle_deserialized": False, "model_rounds": contract["model_rounds"],
                  "iteration_range": contract["iteration_range"]},
        "reference": {"sha256": entries["reference"][1], "hashes": ref["hashes"],
                      "predictions_sha256": ref["predictions_sha256"], "execution": ref["execution"]},
        "predictions": {"file": "predictions.bin", "dtype": "<f4", "count": len(keys),
                        "sha256": sha256_hex(bytes(pred_bytes))},
        "coverage_totals": coverage["totals"],
        "signals_overview": {"months": len(signals["months"]), "months_ranked": len(ranked_months),
                             "months_no_signal_gate_empty": len(signals["months"]) - len(ranked_months)},
        "checks": {"manifest_sha256_verified_before_parse": True, "input_sha256_verified_before_parse": True,
                   "contract_exact": True, "package_preprocessing_id_exact": True,
                   "reference_bound_to_package": True, "source_hash_matches_package": True,
                   "model_hash_matches_reference": True, "runtime_matches_contract": True,
                   "thread_env_single": True, "source_valid": True,
                   "baseline_matrix_matches_package_and_reference": True,
                   "coverage_reconciled_with_matrix": True, "one_label_date_per_month": True,
                   "single_thread_cpu_execution": True, "prediction_bytes_match_reference": True,
                   "rankings_match_reference_predictions": True, "rankings_match_replay_per_date": True},
        "outputs": {name: sha256_hex(data) for name, data in payloads},
    }
    summary_bytes = variants.dumps_strict(summary)
    write_outputs(output, payloads, summary_bytes)
    return {"status": "successful", "summary_sha256": sha256_hex(summary_bytes),
            "months": summary["signals_overview"]}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Offline monthly ranked-signal rebuild (legacy_replay only).")
    p.add_argument("--manifest", required=True, help="manifest JSON (monthly-offline-input/1)")
    p.add_argument("--expected-manifest-sha256", required=True)
    p.add_argument("--output", required=True, help="NEW output directory (must not exist)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        result = run(args)
    except MonthlyError as exc:
        print(f"FAILED (fail-closed): {exc}", file=sys.stderr)
        return 2
    except variants.VariantError as exc:
        print(f"FAILED (variants, fail-closed): {exc}", file=sys.stderr)
        return 2
    except replay.ReplayError as exc:
        print(f"FAILED (replay {exc.phase}, fail-closed): {exc.message}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - never report success on unexpected errors
        print(f"FAILED (unexpected {type(exc).__name__}, fail-closed): {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
