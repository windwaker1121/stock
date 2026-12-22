#!/usr/bin/env python3
"""Offline preprocessing ablation for one fixed, hash-verified XGBoost model.

Four hard-coded variants are rebuilt from the same source Parquet. The
baseline (legacy_gate89) must reproduce the package matrix and the reference
predictions bit-for-bit before any variant result is accepted. See README.md.
No network, no Git, no pickle deserialization. replay.py is used, not edited.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import math
import os
import platform
import re
import sys

import numpy as np

EXPECTED_ROUNDS = 166
ITERATION_RANGE = (0, 166)
FILL_VALUE = -1.1
BASELINE = "legacy_gate89"
VARIANTS = {
    "legacy_gate89": {"transform": "legacy_exp_ratio", "gate": "gate_features_89", "fill_nan": None},
    "tanh_gate89": {"transform": "numpy_tanh", "gate": "gate_features_89", "fill_nan": None},
    "fill_gate89": {"transform": "legacy_exp_ratio", "gate": "gate_features_89", "fill_nan": FILL_VALUE},
    "legacy_gate49": {"transform": "legacy_exp_ratio", "gate": "model_features_49", "fill_nan": None},
}
FORMULAS = {"legacy_exp_ratio": "(exp(x)-exp(-x))/(exp(x)+exp(-x))", "numpy_tanh": "numpy.tanh(x)"}
REQUIREMENTS = {
    "legacy_gate89": "must reproduce package row_keys/shape/matrix_sha256 and reference prediction bytes",
    "tanh_gate89": "row keys identical to baseline",
    "fill_gate89": "row keys identical; only baseline NaN cells replaced by -1.1; finite cells bit-identical",
    "legacy_gate49": "all baseline keys present; common matrix rows and predictions bit-identical",
}
IDENTITY_FIELDS = ("inputs", "model", "reference", "feature_names", "execution", "runtime")
DISCLAIMER = ("Diagnostic comparison of preprocessing variants under one fixed model and fixed "
              "iteration range. It does not assess profitability, trading value or training "
              "correctness; model training provenance is unknown.")
SELECTION_RULE = ("per date: select every stock with score >= the second-highest score "
                  "(order statistic, all ties included); >= 2 stocks per date required")
RANK_RULE = "per date: score descending, then stock_id ascending (Python str order)"
_HEX = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class VariantError(Exception):
    """Fail-closed error."""


# ---------------------------------------------------------------- basic I/O
def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def _hex(value, what):
    if isinstance(value, dict):
        value = value.get("sha256")
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise VariantError(f"{what}: expected lowercase sha256 hex")
    return value


def read_verified(path, expected):
    """Read bytes once and verify SHA-256 before anything parses them."""
    expected = _hex(expected.lower() if isinstance(expected, str) else expected, f"expected hash for {path}")
    with open(path, "rb") as fh:
        data = fh.read()
    got = sha256_hex(data)
    if got != expected:
        raise VariantError(f"sha256 mismatch for {path}: got {got}, expected {expected}")
    return data


def _no_dupes(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise VariantError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _bad_const(name):
    raise VariantError(f"non-finite JSON constant {name}")


def _finite_float(text):
    val = float(text)
    if not math.isfinite(val):
        raise VariantError(f"non-finite JSON number {text}")
    return val


def loads_strict(data):
    try:
        text = data.decode("utf-8")
        return json.loads(text, object_pairs_hook=_no_dupes, parse_constant=_bad_const,
                          parse_float=_finite_float)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VariantError(f"invalid JSON: {exc}") from exc


def dumps_strict(obj):
    return (json.dumps(obj, allow_nan=False, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def create_output_dir(path):
    path = os.path.abspath(path)
    if os.path.lexists(path):
        raise VariantError(f"output path already exists (refusing to overwrite): {path}")
    if not os.path.isdir(os.path.dirname(path)):
        raise VariantError(f"output parent directory does not exist: {os.path.dirname(path)}")
    try:
        os.mkdir(path)
    except FileExistsError as exc:
        raise VariantError(f"output path appeared concurrently: {path}") from exc
    return path


def write_new(path, data):
    try:
        with open(path, "xb") as fh:
            fh.write(data)
    except FileExistsError as exc:
        raise VariantError(f"refusing to overwrite {path}") from exc


# ---------------------------------------------------------------- validation
def validate_keys(keys, what="row_keys"):
    if not isinstance(keys, (list, tuple)):
        raise VariantError(f"{what}: not a list")
    out = []
    for k in keys:
        if not isinstance(k, (list, tuple)) or len(k) != 2:
            raise VariantError(f"{what}: key must be [date, stock_id]: {k!r}")
        d, s = k
        if not isinstance(d, str) or not _DATE.fullmatch(d):
            raise VariantError(f"{what}: invalid date {d!r}")
        try:
            dt.date.fromisoformat(d)
        except ValueError as exc:
            raise VariantError(f"{what}: invalid date {d!r}") from exc
        if not isinstance(s, str) or not s:
            raise VariantError(f"{what}: invalid stock_id {s!r}")
        out.append((d, s))
    if len(set(out)) != len(out):
        raise VariantError(f"{what}: duplicate keys")
    return out


def as_f32_scores(scores, n, what):
    arr = np.asarray(scores, dtype=np.float64)
    if arr.ndim != 1 or arr.shape[0] != n:
        raise VariantError(f"{what}: expected {n} scores")
    if not np.isfinite(arr).all():
        raise VariantError(f"{what}: non-finite score")
    f32 = arr.astype(np.float32)
    if not np.array_equal(f32.astype(np.float64), arr):
        raise VariantError(f"{what}: scores are not exact float32 values")
    return f32


def parse_package(pkg):
    """Extract the legacy_compatibility fields (package is hash-pinned via CLI)."""
    import replay
    try:
        replay.validate_package(pkg)
    except replay.ReplayError as exc:
        raise VariantError(f"package: {exc}") from exc
    lc = pkg
    arts = pkg['artifacts']
    if not isinstance(lc, dict) or not isinstance(arts, dict):
        raise VariantError("package: missing legacy_compatibility/artifacts")
    fn, gf = lc.get("feature_names"), lc.get("gate_features")
    for name, lst, n in (("feature_names", fn, 49), ("gate_features", gf, 89)):
        if (not isinstance(lst, list) or len(lst) != n or len(set(lst)) != n
                or not all(isinstance(c, str) and c for c in lst)):
            raise VariantError(f"package: {name} must be {n} unique non-empty strings")
    keys = validate_keys(lc.get("row_keys"), "package row_keys")
    if keys != sorted(keys):
        raise VariantError("package row_keys not sorted by (date, stock_id)")
    shape = lc.get("shape")
    if shape != [len(keys), 49] or not all(type(v) is int for v in shape):
        raise VariantError(f"package shape {shape!r} inconsistent with row_keys/features")
    if lc.get("matrix_dtype") != "<f8" or lc.get("nan_policy") != "allow":
        raise VariantError("package: matrix_dtype must be '<f8' and nan_policy 'allow'")
    return {"feature_names": fn, "gate_features": gf, "row_keys": [list(k) for k in keys],
            "shape": shape, "matrix_sha256": _hex(lc.get("matrix_sha256"), "package matrix_sha256"),
            "source_sha256": _hex(arts.get("feature_cache_parquet"), "artifacts.feature_cache_parquet"),
            "active_model_sha256": _hex(arts.get("active_model"), "artifacts.active_model")}


def parse_reference(ref, info, package_sha):
    import replay
    try:
        replay.validate_report(ref, 'reference')
    except replay.ReplayError as exc:
        raise VariantError(f"reference: {exc}") from exc
    if ref["mode"] != "pickle":
        raise VariantError("reference: mode is not 'pickle'")
    hashes = ref.get("hashes")
    if not isinstance(hashes, dict):
        raise VariantError("reference: missing hashes")
    h = {k: _hex(hashes.get(k), f"reference hashes.{k}")
         for k in ("package", "matrix", "source_pickle", "exported_json")}
    if h["package"] != package_sha:
        raise VariantError("reference hashes.package != verified package sha256")
    if h["matrix"] != info["matrix_sha256"]:
        raise VariantError("reference hashes.matrix != package matrix_sha256")
    if h["source_pickle"] != info["active_model_sha256"]:
        raise VariantError("reference hashes.source_pickle != package artifacts.active_model")
    for k in ("feature_names", "row_keys", "shape"):
        if ref.get(k) != info[k]:
            raise VariantError(f"reference {k} differs from package")
    preds = ref.get("predictions")
    if not isinstance(preds, list) or not all(type(p) in (float, int) for p in preds):
        raise VariantError("reference predictions must be a list of numbers")
    pbytes = as_f32_scores(preds, len(info["row_keys"]), "reference predictions").astype("<f4").tobytes()
    if _hex(ref.get("predictions_sha256"), "reference predictions_sha256") != sha256_hex(pbytes):
        raise VariantError("reference predictions_sha256 does not match predictions")
    ex = ref.get("execution")
    if not isinstance(ex, dict) or ex.get("iteration_range") != list(ITERATION_RANGE):
        raise VariantError(f"reference execution.iteration_range must be {list(ITERATION_RANGE)}")
    checks = ref.get("checks")
    if not isinstance(checks, dict) or any(checks.get(k) is not True for k in ("repeat", "booster", "json_roundtrip")):
        raise VariantError("reference checks repeat/booster/json_roundtrip must all be true")
    return {"hashes": h, "prediction_bytes": pbytes, "predictions_sha256": sha256_hex(pbytes), "execution": ex}


def validate_source(df, required):
    import pandas as pd
    if not isinstance(df, pd.DataFrame):
        raise VariantError("source: not a DataFrame")
    idx = df.index
    if not isinstance(idx, pd.MultiIndex) or list(idx.names) != ["stock_id", "date"]:
        raise VariantError("source index must be MultiIndex ['stock_id', 'date']")
    if not df.columns.is_unique:
        raise VariantError("source has duplicate columns")
    cols = set(df.columns)
    missing = [c for c in required if c not in cols]
    if missing:
        raise VariantError(f"source missing required columns: {missing[:5]}")
    bad = [c for c in df.columns if df[c].dtype != np.float64]
    if bad:
        raise VariantError(f"source columns not float64: {bad[:5]}")
    if not all(isinstance(s, str) and s for s in idx.get_level_values("stock_id")):
        raise VariantError("source stock_id must be non-empty strings")
    dates = idx.get_level_values("date")
    if not isinstance(dates, pd.DatetimeIndex) or dates.tz is not None or dates.hasnans:
        raise VariantError("source date must be tz-naive timestamps without NaT")
    if not bool((dates == dates.normalize()).all()):
        raise VariantError("source dates must be midnight timestamps")
    if not idx.is_unique:
        raise VariantError("source has duplicate (stock_id, date) rows")


# ---------------------------------------------------------------- transforms
def legacy_exp_ratio(x):
    # Overflow / inf/inf are expected here (raw Inf, large x) and yield NaN by design.
    with np.errstate(over="ignore", invalid="ignore"):
        ep = np.exp(x)
        en = np.exp(-x)
        return (ep - en) / (ep + en)


def gate_columns(name, feature_names, gate_features):
    return list(gate_features) if VARIANTS[name]["gate"] == "gate_features_89" else list(feature_names)


def build_variant(df, name, feature_names, gate_features):
    cfg = VARIANTS[name]
    sub = df.dropna(subset=gate_columns(name, feature_names, gate_features))  # before transform
    sids = list(sub.index.get_level_values("stock_id"))
    dates = list(sub.index.get_level_values("date").strftime("%Y-%m-%d"))
    order = sorted(range(len(sids)), key=lambda i: (dates[i], sids[i]))
    keys = [[dates[i], sids[i]] for i in order]
    raw = sub.loc[:, list(feature_names)].to_numpy(dtype=np.float64, copy=True)
    x = np.ascontiguousarray(raw[np.asarray(order, dtype=np.intp)], dtype="<f8")
    out = legacy_exp_ratio(x) if cfg["transform"] == "legacy_exp_ratio" else np.tanh(x)
    if cfg["fill_nan"] is not None:
        out = np.where(np.isnan(out), cfg["fill_nan"], out)
    out = np.ascontiguousarray(out, dtype="<f8")
    if np.isinf(out).any():
        raise VariantError(f"{name}: Inf would reach the model matrix")
    validate_keys(keys, f"{name} row keys")
    return keys, out


def verify_baseline(keys, mat, info, ref_matrix_sha):
    if keys != info["row_keys"]:
        raise VariantError("baseline row_keys differ from package")
    if list(mat.shape) != info["shape"]:
        raise VariantError(f"baseline shape {list(mat.shape)} != package {info['shape']}")
    sha = sha256_hex(np.ascontiguousarray(mat, dtype="<f8").tobytes())
    if sha != info["matrix_sha256"] or sha != ref_matrix_sha:
        raise VariantError(f"baseline matrix sha256 {sha} != package/reference")


# ---------------------------------------------------------------- variant checks
def check_fill(base_mat, fill_mat, fill_value=FILL_VALUE):
    if base_mat.shape != fill_mat.shape:
        raise VariantError("fill: shape differs from baseline")
    bn = np.isnan(base_mat)
    if np.isnan(fill_mat).any():
        raise VariantError("fill: NaN remains")
    bu = np.ascontiguousarray(base_mat, "<f8").view("<u8")
    fu = np.ascontiguousarray(fill_mat, "<f8").view("<u8")
    if not np.array_equal(bu[~bn], fu[~bn]):
        raise VariantError("fill: finite baseline cells changed")
    if not (fu[bn] == np.array([fill_value], "<f8").view("<u8")[0]).all():
        raise VariantError("fill: NaN cells not replaced by fill value exactly")


def check_gate49(base_keys, base_mat, base_preds, keys, mat, preds):
    pos = {tuple(k): i for i, k in enumerate(keys)}
    if any(tuple(k) not in pos for k in base_keys):
        raise VariantError("gate49: baseline keys missing")
    idx = np.asarray([pos[tuple(k)] for k in base_keys], dtype=np.intp)
    if np.ascontiguousarray(mat[idx], "<f8").tobytes() != np.ascontiguousarray(base_mat, "<f8").tobytes():
        raise VariantError("gate49: common matrix rows differ from baseline")
    if np.asarray(preds, "<f4")[idx].tobytes() != np.asarray(base_preds, "<f4").tobytes():
        raise VariantError("gate49: common predictions differ from baseline")


def check_variant_requirements(name, base_keys, base_mat, base_preds, keys, mat, preds):
    if name in ("tanh_gate89", "fill_gate89") and keys != base_keys:
        raise VariantError(f"{name}: row keys differ from baseline")
    if name == "fill_gate89":
        check_fill(base_mat, mat)
    if name == "legacy_gate49":
        check_gate49(base_keys, base_mat, base_preds, keys, mat, preds)


def check_comparable(base, var):
    """Identity fields must match exactly; returns explicit variant_config differences."""
    for rep in (base, var):
        if rep.get("status") != "successful":
            raise VariantError("comparison requires successful reports")
    for f in IDENTITY_FIELDS:
        if f not in base or f not in var or base[f] != var[f]:
            raise VariantError(f"identity mismatch between baseline and variant: {f}")
    bc, vc = base.get("variant_config", {}), var.get("variant_config", {})
    return {k: {"baseline": bc.get(k), "variant": vc.get(k)}
            for k in sorted(set(bc) | set(vc)) if bc.get(k) != vc.get(k)}


# ---------------------------------------------------------------- comparisons
def _check_matrix(m, n, f, what):
    arr = np.asarray(m)
    if arr.dtype != np.float64 or arr.shape != (n, f):
        raise VariantError(f"{what}: matrix must be float64 shape {(n, f)}")
    if np.isinf(arr).any():
        raise VariantError(f"{what}: Inf in matrix")
    return np.ascontiguousarray(arr, dtype="<f8")


def compare_matrices(base_keys, base_mat, var_keys, var_mat, feature_names):
    bk, vk = validate_keys(base_keys, "baseline keys"), validate_keys(var_keys, "variant keys")
    B0 = _check_matrix(base_mat, len(bk), len(feature_names), "baseline")
    V0 = _check_matrix(var_mat, len(vk), len(feature_names), "variant")
    vpos = {k: i for i, k in enumerate(vk)}
    pairs = [(i, vpos[k]) for i, k in enumerate(bk) if k in vpos]
    B = B0[np.asarray([p[0] for p in pairs], dtype=np.intp)]
    V = V0[np.asarray([p[1] for p in pairs], dtype=np.intp)]
    bn, vn = np.isnan(B), np.isnan(V)
    ff = ~bn & ~vn
    bitdiff = B.view("<u8") != V.view("<u8")
    fbit = ff & bitdiff
    n2f, f2n = bn & ~vn, ~bn & vn
    changed = n2f | f2n | fbit
    absd = np.abs(V[ff] - B[ff])
    return {
        "common_rows": len(pairs), "added_rows": len(vk) - len(pairs), "removed_rows": len(bk) - len(pairs),
        "rows_bytes_identical": int((~bitdiff).all(axis=1).sum()),
        "both_nan": int((bn & vn).sum()), "nan_to_finite": int(n2f.sum()), "finite_to_nan": int(f2n.sum()),
        "finite_bit_diff": int(fbit.sum()),
        "signed_zero_bit_diff": int((fbit & (B == 0) & (V == 0)).sum()),
        "max_finite_abs_diff": float(absd.max()) if absd.size else None,
        "per_feature": {f: {"changed_cells": int(changed[:, j].sum()), "nan_to_finite": int(n2f[:, j].sum()),
                            "finite_to_nan": int(f2n[:, j].sum())} for j, f in enumerate(feature_names)},
    }


def _rank_and_select(sids, scores):
    vals = [float(x) for x in scores]
    if len(vals) < 2:
        raise VariantError("selection requires >= 2 stocks per date")
    order = sorted(range(len(sids)), key=lambda i: (-vals[i], sids[i]))
    ranks = {sids[i]: r for r, i in enumerate(order, 1)}
    desc = sorted(vals, reverse=True)
    sel = {s for s, v in zip(sids, vals) if v >= desc[1]}
    return ranks, sel, (desc[1] - desc[2] if len(desc) >= 3 else None)


def _months(dates):
    return len({d[:7] for d in dates})


def compare_scores(base_keys, base_scores, var_keys, var_scores):
    """Align by (date, stock_id) key, never by position."""
    bk, vk = validate_keys(base_keys, "baseline keys"), validate_keys(var_keys, "variant keys")
    bs = as_f32_scores(base_scores, len(bk), "baseline scores")
    vs = as_f32_scores(var_scores, len(vk), "variant scores")
    bd, vd = {}, {}
    for (d, s), x in zip(bk, bs):
        bd.setdefault(d, {})[s] = x
    for (d, s), x in zip(vk, vs):
        vd.setdefault(d, {})[s] = x
    per_date, diffs = [], []
    flags = {"coverage": [], "score": [], "rank": [], "common_sel": [], "full_sel": []}
    tot = {"numeric": 0, "bitwise": 0, "common": 0, "added": 0, "removed": 0}
    for d in sorted(set(bd) | set(vd)):
        b, v = bd.get(d, {}), vd.get(d, {})
        common = sorted(set(b) & set(v))
        added, removed = sorted(set(v) - set(b)), sorted(set(b) - set(v))
        e = {"date": d, "baseline_count": len(b), "variant_count": len(v), "common_count": len(common),
             "added_keys": added, "removed_keys": removed, "coverage_changed": bool(added or removed),
             "common": None}
        score_changed = False
        if common:
            cb = np.array([b[s] for s in common], dtype=np.float32)
            cv = np.array([v[s] for s in common], dtype=np.float32)
            diff = cv.astype(np.float64) - cb.astype(np.float64)
            diffs.append(diff)
            rb, sb, gb = _rank_and_select(common, cb)
            rv, sv, gv = _rank_and_select(common, cv)
            nd, bw = int((cb != cv).sum()), int((cb.view(np.uint32) != cv.view(np.uint32)).sum())
            score_changed = bw > 0
            moved = [s for s in common if rb[s] != rv[s]]
            e["common"] = {
                "numeric_diff_count": nd, "bitwise_diff_count": bw,
                "max_abs_diff": float(np.abs(diff).max()), "rmse": float(math.sqrt(float(np.mean(diff * diff)))),
                "rank_changed_count": len(moved),
                "max_rank_displacement": max(abs(rb[s] - rv[s]) for s in common),
                "baseline_selected": sorted(sb), "variant_selected": sorted(sv),
                "selection_added": sorted(sv - sb), "selection_removed": sorted(sb - sv),
                "baseline_selected_count": len(sb), "variant_selected_count": len(sv),
                "selection_changed": sb != sv,
                "baseline_second_third_gap": gb, "variant_second_third_gap": gv}
            tot["numeric"] += nd
            tot["bitwise"] += bw
            if moved:
                flags["rank"].append(d)
            if sb != sv:
                flags["common_sel"].append(d)
        fb_s, fv_s = sorted(b), sorted(v)
        _, sfb, gfb = _rank_and_select(fb_s, [b[s] for s in fb_s]) if b else ({}, set(), None)
        _, sfv, gfv = _rank_and_select(fv_s, [v[s] for s in fv_s]) if v else ({}, set(), None)
        full_changed = sfb != sfv
        e["full"] = {"baseline_selected": sorted(sfb), "variant_selected": sorted(sfv),
                     "selection_added": sorted(sfv - sfb), "selection_removed": sorted(sfb - sfv),
                     "added_rows_selected": sorted(sfv & set(added)),
                     "removed_rows_were_selected": sorted(sfb & set(removed)),
                     "baseline_second_third_gap": gfb, "variant_second_third_gap": gfv,
                     "selection_changed": full_changed}
        cov = e["coverage_changed"]
        e["change_kind"] = {(False, False): "none", (True, False): "coverage_only",
                            (False, True): "score_only", (True, True): "coverage_and_score"}[(cov, score_changed)]
        e["full_selection_change_source"] = e["change_kind"] if full_changed else None
        for flag, on in (("coverage", cov), ("score", score_changed), ("full_sel", full_changed)):
            if on:
                flags[flag].append(d)
        tot["common"] += len(common)
        tot["added"] += len(added)
        tot["removed"] += len(removed)
        per_date.append(e)
    alld = np.concatenate(diffs) if diffs else np.zeros(0)
    agg = {"dates_total": len(per_date), "common_keys": tot["common"], "added_keys": tot["added"],
           "removed_keys": tot["removed"], "numeric_score_diff_total": tot["numeric"],
           "bitwise_score_diff_total": tot["bitwise"],
           "max_abs_diff": float(np.abs(alld).max()) if alld.size else None,
           "rmse": float(math.sqrt(float(np.mean(alld * alld)))) if alld.size else None}
    for flag, label in (("coverage", "coverage_changed"), ("score", "score_changed"), ("rank", "ranking_changed"),
                        ("common_sel", "common_selection_changed"), ("full_sel", "full_selection_changed")):
        agg[f"dates_{label}"] = len(flags[flag])
        agg[f"months_{label}"] = _months(flags[flag])
    return {"aggregate": agg, "per_date": per_date}


# ---------------------------------------------------------------- model / runtime
def load_model(model_bytes, pkg, replay, xgb):
    model = xgb.XGBRegressor()
    model.load_model(bytearray(model_bytes))  # verified in-memory bytes, no re-read of the file
    rounds = model.get_booster().num_boosted_rounds()
    if rounds != EXPECTED_ROUNDS:
        raise VariantError(f"model has {rounds} rounds, expected {EXPECTED_ROUNDS}")
    info, execution = replay.prepare(model, pkg, xgb)
    if execution.get('iteration_range') != list(ITERATION_RANGE):
        raise VariantError('prepared model iteration_range differs from fixed reference range')
    return model, {"prepare_info": info, "prepare_execution": execution,
                   "iteration_range": list(ITERATION_RANGE), "model_rounds": rounds}


def predict(model, matrix, feature_names, replay, xgb):
    import pandas as pd
    frame = pd.DataFrame(matrix, columns=list(feature_names), copy=True)
    packed = replay.predict_checks(model, frame, ITERATION_RANGE, np, xgb)
    if not isinstance(packed, (bytes, bytearray)) or len(packed) != 4 * matrix.shape[0]:
        raise VariantError("predict_checks returned unexpected bytes")
    preds = np.frombuffer(bytes(packed), dtype="<f4")
    if not np.isfinite(preds).all():
        raise VariantError("non-finite prediction")
    return bytes(packed), preds


def runtime_versions():
    import pandas
    import pyarrow
    import xgboost
    import sklearn
    return {"python": sys.version.split()[0], "platform": platform.platform(), "numpy": np.__version__,
            "pandas": pandas.__version__, "pyarrow": pyarrow.__version__, "xgboost": xgboost.__version__,
            "sklearn": sklearn.__version__,
            "env": {k: os.environ.get(k) for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")}}


def variant_config(name, feature_names, gate_features):
    cfg = VARIANTS[name]
    return {"name": name, "transform": cfg["transform"], "formula": FORMULAS[cfg["transform"]],
            "gate": cfg["gate"], "gate_columns": gate_columns(name, feature_names, gate_features),
            "dropna": "drop rows with any NaN in gate columns, before transform",
            "fill_nan_value": cfg["fill_nan"], "sort": ["date", "stock_id"],
            "requirement": REQUIREMENTS[name]}


def make_report(name, keys, mat, pred_bytes, preds, common, info):
    nan = np.isnan(mat)
    return {"schema": "stock_preprocess_variant_report/1", "status": "successful", "variant": name,
            "is_baseline": name == BASELINE,
            "variant_config": variant_config(name, info["feature_names"], info["gate_features"]),
            **common, "row_keys": keys, "shape": list(mat.shape), "matrix_file": "matrix.bin",
            "matrix_dtype": "<f8", "matrix_order": "C", "matrix_sha256": sha256_hex(mat.tobytes()),
            "predictions_dtype": "<f4", "predictions_sha256": sha256_hex(pred_bytes),
            "predictions": [float(x) for x in preds],
            "checks": {"repeat": True, "booster": True, "no_inf_in_matrix": True, "predictions_finite": True,
                       "baseline_matches_package_and_reference": True, "variant_requirement_passed": True},
            "nan_count": int(nan.sum()),
            "nan_count_per_feature": {f: int(nan[:, j].sum()) for j, f in enumerate(info["feature_names"])}}


def build_summary(reports, matrices):
    base = reports[BASELINE]
    out = {"schema": "stock_preprocess_variant_summary/1", "status": "successful", "baseline_variant": BASELINE,
           "disclaimer": DISCLAIMER, "selection_rule": SELECTION_RULE, "rank_rule": RANK_RULE,
           "alignment": "by validated unique (date, stock_id) keys; added/removed rows never treated as zero",
           "identity": {k: base[k] for k in IDENTITY_FIELDS}, "variants": {}}
    for name, rep in reports.items():
        if name == BASELINE:
            continue
        out["variants"][name] = {
            "config_differences_vs_baseline": check_comparable(base, rep),
            "requirement": REQUIREMENTS[name], "requirement_passed": True,
            "matrix_diagnostics": compare_matrices(base["row_keys"], matrices[BASELINE], rep["row_keys"],
                                                   matrices[name], base["feature_names"]),
            "score_comparison": compare_scores(base["row_keys"], base["predictions"],
                                               rep["row_keys"], rep["predictions"])}
    return out


# ---------------------------------------------------------------- main
def run(args):
    import pandas as pd
    import xgboost as xgb
    import replay
    if os.path.lexists(args.output):
        raise VariantError(f"output path already exists (refusing to overwrite): {args.output}")
    pkg_bytes = read_verified(args.package, args.expected_package_sha256)
    pkg_sha = sha256_hex(pkg_bytes)
    pkg = loads_strict(pkg_bytes)
    info = parse_package(pkg)
    ref_bytes = read_verified(args.reference, args.expected_reference_sha256)
    ref = parse_reference(loads_strict(ref_bytes), info, pkg_sha)
    model_bytes = read_verified(args.model, ref["hashes"]["exported_json"])
    src_bytes = read_verified(args.source, info["source_sha256"])
    df = pd.read_parquet(io.BytesIO(src_bytes))
    validate_source(df, sorted(set(info["feature_names"]) | set(info["gate_features"])))
    built = {n: build_variant(df, n, info["feature_names"], info["gate_features"]) for n in VARIANTS}
    bk, bm = built[BASELINE]
    verify_baseline(bk, bm, info, ref["hashes"]["matrix"])
    model, execution = load_model(model_bytes, pkg, replay, xgb)
    preds = {BASELINE: predict(model, bm, info["feature_names"], replay, xgb)}
    if preds[BASELINE][0] != ref["prediction_bytes"]:
        raise VariantError("baseline prediction bytes differ from reference")
    for name in VARIANTS:
        if name != BASELINE:
            keys, mat = built[name]
            preds[name] = predict(model, mat, info["feature_names"], replay, xgb)
            check_variant_requirements(name, bk, bm, preds[BASELINE][1], keys, mat, preds[name][1])
    common = {
        "inputs": {"source_parquet_sha256": info["source_sha256"], "package_sha256": pkg_sha,
                   "reference_sha256": sha256_hex(ref_bytes), "model_json_sha256": sha256_hex(model_bytes)},
        "model": {"model_json_sha256": sha256_hex(model_bytes), "source_pickle_sha256": info["active_model_sha256"],
                  "model_rounds": EXPECTED_ROUNDS, "iteration_range": list(ITERATION_RANGE),
                  "loader": "xgboost.XGBRegressor().load_model(bytearray(verified_bytes))",
                  "pickle_deserialized": False},
        "reference": {"hashes": ref["hashes"], "predictions_sha256": ref["predictions_sha256"],
                      "execution": ref["execution"], "baseline_prediction_bytes_match": True},
        "feature_names": info["feature_names"], "execution": execution, "runtime": runtime_versions()}
    reports = {n: make_report(n, built[n][0], built[n][1], preds[n][0], preds[n][1], common, info) for n in VARIANTS}
    summary = build_summary(reports, {n: built[n][1] for n in VARIANTS})
    blobs = {n: dumps_strict(r) for n, r in reports.items()}
    sblob = dumps_strict(summary)  # serialize everything before creating the output directory
    out = create_output_dir(args.output)
    for n in VARIANTS:
        os.mkdir(os.path.join(out, n))
        write_new(os.path.join(out, n, "matrix.bin"), built[n][1].tobytes())
    for n in VARIANTS:
        write_new(os.path.join(out, n, "report.json"), blobs[n])
    write_new(os.path.join(out, "summary.json"), sblob)  # written last: completeness marker
    lines = [f"{n}: rows={reports[n]['shape'][0]} nan={reports[n]['nan_count']} "
             f"matrix={reports[n]['matrix_sha256'][:12]} pred={reports[n]['predictions_sha256'][:12]}"
             for n in VARIANTS]
    for n, v in summary["variants"].items():
        a = v["score_comparison"]["aggregate"]
        lines.append(f"{n} vs baseline: added={a['added_keys']} removed={a['removed_keys']} "
                     f"bitdiff={a['bitwise_score_diff_total']} rank_dates={a['dates_ranking_changed']} "
                     f"full_sel_dates={a['dates_full_selection_changed']}")
    lines.append(f"summary: {os.path.join(out, 'summary.json')}")
    return lines


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Offline preprocessing ablation (fixed model).")
    p.add_argument("--source", required=True, help="source feature cache Parquet")
    p.add_argument("--package", required=True, help="package JSON")
    p.add_argument("--expected-package-sha256", required=True)
    p.add_argument("--reference", required=True, help="prior real-model replay report JSON")
    p.add_argument("--expected-reference-sha256", required=True)
    p.add_argument("--model", required=True, help="verified exported XGBoost JSON model")
    p.add_argument("--output", required=True, help="NEW output directory (must not exist)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        lines = run(args)
    except VariantError as exc:
        print(f"FAILED (fail-closed): {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        rp = sys.modules.get("replay")
        if rp is not None and isinstance(exc, getattr(rp, "ReplayError", ())):
            print(f"FAILED (replay, fail-closed): {exc}", file=sys.stderr)
            return 2
        raise
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
