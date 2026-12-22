#!/usr/bin/env python3
"""Fixed-model 2x2 factorial isolation of the legacy exp-ratio -> numpy.tanh switch.

Inputs are the prior stage's baseline matrix B (legacy_gate89, NaN allowed) and the
stable tanh matrix T (tanh_gate89, all finite), same rows/features. Four states:
  baseline (00) = B
  finite_only (10) = B with T copied ONLY where B is finite (B NaN payload bits kept)
  missing_only (01) = B with T copied ONLY where B is NaN (B finite bits kept)
  combined (11) = T
Each state is scored by the same hash-verified XGBoost JSON model (inference only,
no retraining). Endpoints must reproduce prior prediction bytes before hybrids are
accepted. Reuses replay.py / variants.py; no pickle, no network, no training.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

import replay
import variants
from variants import VariantError, sha256_hex

MANIFEST_SCHEMA = "preprocessing-factors-input/1"
STATE_SCHEMA = "preprocessing-factor-state/1"
SUMMARY_SCHEMA = "preprocessing-factor-summary/1"
PRIOR_SCHEMA = "stock_preprocess_variant_report/1"
FILE_KEYS = ("package", "baseline_report", "baseline_matrix", "tanh_report", "tanh_matrix", "model")
BASE_VARIANT, TANH_VARIANT = "legacy_gate89", "tanh_gate89"
STATES = ("baseline", "finite_only", "missing_only", "combined")
FACTORS = {
    "baseline": {"code": "00", "finite_cells_source": "baseline_matrix", "missing_cells_source": "baseline_matrix"},
    "finite_only": {"code": "10", "finite_cells_source": "tanh_matrix", "missing_cells_source": "baseline_matrix"},
    "missing_only": {"code": "01", "finite_cells_source": "baseline_matrix", "missing_cells_source": "tanh_matrix"},
    "combined": {"code": "11", "finite_cells_source": "tanh_matrix", "missing_cells_source": "tanh_matrix"},
}
MASK_RULE = "masks from baseline matrix B only: finite = isfinite(B), missing = isnan(B); B must contain no Inf"
OPERATION = "fixed-model inference on recombined preprocessed inputs; this is NOT model retraining"
PRIOR_CHECKS = ("repeat", "booster", "no_inf_in_matrix", "predictions_finite",
                "baseline_matches_package_and_reference", "variant_requirement_passed")
EXPECTED_CONFIG_DIFF = {"name", "transform", "formula", "requirement"}
LIMITATIONS = [
    "Controlled computational effect on one fixed model, one fixed dataset and one fixed runtime/image; "
    "not a general statement about XGBoost or about tanh vs exp-ratio.",
    "Says nothing about profitability, trading value or backtest performance.",
    "Not a statement about the preprocessing actually used in training; no model was retrained or refit.",
    "finite_only and missing_only are diagnostic hybrid inputs, not the project's production preprocessing contract.",
    "Masks are defined by baseline NaN positions only; the cause of each baseline NaN is not inferred here.",
    "The explicit float32 cast comparison is an input diagnostic; actual effects are established by replaying "
    "the fixed model. Not every finite difference is asserted to vanish.",
    "Interaction Y11-Y10-Y01+Y00 is computed in float64 from float32 predictions and measures observed "
    "computational non-additivity; it is not a general causal claim.",
    "Selection/rank summaries use the diagnostic top-2-with-ties rule from variants.py, not a strategy.",
]


class FactorError(VariantError):
    """Fail-closed error of this stage."""


def _req(cond, msg):
    if not cond:
        raise FactorError(msg)


def _jsonish(obj):
    return json.loads(json.dumps(obj, allow_nan=False))


# ---------------------------------------------------------------- inputs
def load_manifest(path, expected):
    """Hash-verify manifest before parsing, then read+verify ALL six files before any parse."""
    data = replay.read_verified(path, expected, "manifest")
    man = replay.loads_strict(data, "manifest")
    _req(isinstance(man, dict) and set(man) == {"schema", "files"}, "manifest: keys must be exactly {schema, files}")
    _req(man["schema"] == MANIFEST_SCHEMA, f"manifest: schema must be {MANIFEST_SCHEMA}")
    files = man["files"]
    _req(isinstance(files, dict) and set(files) == set(FILE_KEYS), f"manifest: files keys must be exactly {FILE_KEYS}")
    base = os.path.dirname(os.path.abspath(path))
    hashes, blobs = {}, {}
    for key in FILE_KEYS:
        e = files[key]
        _req(isinstance(e, dict) and set(e) == {"path", "sha256"} and isinstance(e["path"], str) and e["path"]
             and replay.is_hex(e["sha256"]), f"manifest: files.{key} must be {{path, sha256(lowercase hex)}}")
        blobs[key] = replay.read_verified(os.path.join(base, e["path"]), e["sha256"], key)
        hashes[key] = e["sha256"]
    return {"manifest_sha256": sha256_hex(data), "files": hashes}, blobs


def decode_matrix(data, shape, what):
    n, f = shape
    _req(n >= 1 and f >= 1, f"{what}: no rows/features")
    _req(len(data) == n * f * 8, f"{what}: byte length {len(data)} != N*F*8={n * f * 8}")
    mat = np.frombuffer(bytes(data), dtype="<f8").reshape(n, f).copy()  # memcpy: bits preserved
    _req(mat.tobytes() == bytes(data), f"{what}: decoded bytes differ from file bytes")
    _req(not np.isinf(mat).any(), f"{what}: Inf is forbidden")
    return mat


def check_prior_report(rep, variant, info, hashes, mat):
    """Validate one prior variants.py report against verified inputs; return its f32 prediction bytes."""
    w, is_base = f"{variant} report", variant == BASE_VARIANT
    _req(isinstance(rep, dict), f"{w}: not a JSON object")
    _req(rep.get("schema") == PRIOR_SCHEMA and rep.get("status") == "successful", f"{w}: schema/status invalid")
    _req(rep.get("variant") == variant and rep.get("is_baseline") is is_base, f"{w}: variant/is_baseline mismatch")
    _req(rep.get("variant_config") == variants.variant_config(variant, info["feature_names"], info["gate_features"]),
         f"{w}: variant_config is not the explicit {variant} configuration")
    inp, mdl, ref = rep.get("inputs"), rep.get("model"), rep.get("reference")
    _req(all(isinstance(x, dict) for x in (inp, mdl, ref)), f"{w}: inputs/model/reference must be objects")
    _req(inp.get("package_sha256") == hashes["package"], f"{w}: inputs.package_sha256 != verified package")
    _req(inp.get("source_parquet_sha256") == info["source_sha256"], f"{w}: source parquet hash != package artifact")
    _req(replay.is_hex(inp.get("reference_sha256")), f"{w}: inputs.reference_sha256 invalid")
    _req(inp.get("model_json_sha256") == hashes["model"] and mdl.get("model_json_sha256") == hashes["model"],
         f"{w}: model_json_sha256 != verified model")
    _req(mdl.get("source_pickle_sha256") == info["active_model_sha256"],
         f"{w}: model.source_pickle_sha256 != package artifacts.active_model")
    _req(mdl.get("model_rounds") == variants.EXPECTED_ROUNDS and mdl.get("pickle_deserialized") is False
         and mdl.get("iteration_range") == list(variants.ITERATION_RANGE), f"{w}: model rounds/range/pickle invalid")
    rh = ref.get("hashes")
    _req(isinstance(rh, dict) and rh.get("package") == hashes["package"] and rh.get("matrix") == info["matrix_sha256"]
         and rh.get("source_pickle") == info["active_model_sha256"] and rh.get("exported_json") == hashes["model"]
         and ref.get("baseline_prediction_bytes_match") is True, f"{w}: reference identity mismatch")
    _req(rep.get("feature_names") == info["feature_names"], f"{w}: feature_names differ from package (order matters)")
    _req(rep.get("row_keys") == info["row_keys"], f"{w}: row_keys differ from package (order matters)")
    _req(rep.get("shape") == info["shape"], f"{w}: shape differs from package")
    _req(rep.get("matrix_file") == "matrix.bin" and rep.get("matrix_dtype") == "<f8"
         and rep.get("matrix_order") == "C", f"{w}: matrix file/dtype/order invalid")
    mhash = hashes["baseline_matrix" if is_base else "tanh_matrix"]
    _req(rep.get("matrix_sha256") == mhash, f"{w}: matrix_sha256 != verified matrix file")
    if is_base:
        _req(mhash == info["matrix_sha256"], f"{w}: baseline matrix != package matrix_sha256")
    nan = np.isnan(mat)
    _req(rep.get("nan_count") == int(nan.sum()) and rep.get("nan_count_per_feature")
         == {f: int(nan[:, j].sum()) for j, f in enumerate(info["feature_names"])}, f"{w}: NaN counts mismatch")
    _req(is_base or rep["nan_count"] == 0, f"{w}: tanh report must be all finite")
    chk = rep.get("checks")
    _req(isinstance(chk, dict) and set(chk) == set(PRIOR_CHECKS) and all(v is True for v in chk.values()),
         f"{w}: checks must be exactly {PRIOR_CHECKS}, all true")
    preds = rep.get("predictions")
    _req(rep.get("predictions_dtype") == "<f4" and isinstance(preds, list)
         and all(type(p) is float for p in preds), f"{w}: predictions must be a <f4 float list")
    pb = variants.as_f32_scores(preds, info["shape"][0], w).astype("<f4").tobytes()
    _req(sha256_hex(pb) == rep.get("predictions_sha256"), f"{w}: predictions_sha256 mismatch")
    return pb


def parse_inputs(blobs, hashes):
    pkg = replay.validate_package(replay.loads_strict(blobs["package"], "package"))
    info = variants.parse_package(pkg)  # 49 ordered features, sorted unique keys, shape
    _req(hashes["baseline_matrix"] == info["matrix_sha256"], "baseline_matrix sha256 != package matrix_sha256")
    B = decode_matrix(blobs["baseline_matrix"], info["shape"], "baseline_matrix")
    T = decode_matrix(blobs["tanh_matrix"], info["shape"], "tanh_matrix")
    _req(bool(np.isfinite(T).all()), "tanh_matrix must be all finite")
    base = replay.loads_strict(blobs["baseline_report"], "baseline_report")
    tanh = replay.loads_strict(blobs["tanh_report"], "tanh_report")
    bp = check_prior_report(base, BASE_VARIANT, info, hashes, B)
    tp = check_prior_report(tanh, TANH_VARIANT, info, hashes, T)
    diff = variants.check_comparable(base, tanh)
    _req(set(diff) == EXPECTED_CONFIG_DIFF, f"prior reports must differ only in {sorted(EXPECTED_CONFIG_DIFF)}")
    _req(base["reference"]["predictions_sha256"] == base["predictions_sha256"],
         "baseline report predictions differ from its reference")
    return {"pkg": pkg, "info": info, "hashes": hashes, "B": B, "T": T, "base_report": base,
            "tanh_report": tanh, "base_pred": bp, "tanh_pred": tp, "model_bytes": blobs["model"],
            "config_differences": diff}


# ---------------------------------------------------------------- factorial states
def check_pair(B, T):
    for what, a in (("baseline", B), ("tanh", T)):
        _req(isinstance(a, np.ndarray) and a.dtype.str == "<f8" and a.ndim == 2, f"{what}: must be 2-D '<f8' array")
    _req(B.shape == T.shape, f"shape mismatch {B.shape} vs {T.shape}")
    _req(B.shape[0] >= 1 and B.shape[1] >= 1, "no rows/features")
    _req(not np.isinf(B).any(), "baseline contains Inf")
    _req(bool(np.isfinite(T).all()), "tanh matrix must be all finite (no NaN/Inf)")


def verify_states(states, fin):
    """Bitwise (uint64) verification; never compares or merges as floats, so NaN bits are never canonicalized."""
    miss = ~fin
    u = {s: np.ascontiguousarray(m).view("<u8") for s, m in states.items()}
    uB, uT, u10, u01 = u["baseline"], u["combined"], u["finite_only"], u["missing_only"]
    out = {
        "finite_only_tanh_on_finite": np.array_equal(u10[fin], uT[fin]),
        "finite_only_nan_payload_preserved": np.array_equal(u10[miss], uB[miss]),
        "missing_only_tanh_on_missing": np.array_equal(u01[miss], uT[miss]),
        "missing_only_finite_bits_preserved": np.array_equal(u01[fin], uB[fin]),
        "recompose_combined_bitwise": np.array_equal(np.where(fin, u10, u01), uT),
        "recompose_baseline_bitwise": np.array_equal(np.where(fin, u01, u10), uB),
    }
    bad = [k for k, v in out.items() if not v]
    _req(not bad, f"factorial construction failed: {bad}")
    return {k: True for k in out}


def build_states(B, T):
    check_pair(B, T)
    B, T = np.ascontiguousarray(B), np.ascontiguousarray(T)
    miss = np.isnan(B)
    fin = ~miss
    s10, s01 = B.copy(order="C"), B.copy(order="C")
    np.copyto(s10, T, where=fin)   # same dtype: raw element copy, no arithmetic
    np.copyto(s01, T, where=miss)
    states = {"baseline": B.copy(order="C"), "finite_only": s10, "missing_only": s01, "combined": T.copy(order="C")}
    checks = verify_states(states, fin)
    checks.update(mask_rule=MASK_RULE, finite_cells=int(fin.sum()), missing_cells=int(miss.sum()),
                  distinct_baseline_nan_bit_patterns=int(np.unique(B.view("<u8")[miss]).size))
    return states, checks


# ---------------------------------------------------------------- diagnostics
def cell_diffs(A, V):
    """float64 and float32-cast diffs on both-finite cells; NaN transitions separately."""
    an, vn = np.isnan(A), np.isnan(V)
    ff = ~an & ~vn
    ua, uv = np.ascontiguousarray(A).view("<u8"), np.ascontiguousarray(V).view("<u8")
    a, v = A[ff], V[ff]
    num, bit = a != v, ua[ff] != uv[ff]
    with np.errstate(over="ignore"):
        a32, v32 = a.astype(np.float32), v.astype(np.float32)
    num32, bit32 = a32 != v32, a32.view("<u4") != v32.view("<u4")
    d64 = np.abs(v - a)
    d32 = np.abs(v32.astype(np.float64) - a32.astype(np.float64))
    return {"both_finite_cells": int(ff.sum()),
            "float64": {"numeric_diff": int(num.sum()), "bit_diff": int(bit.sum()),
                        "signed_zero_only": int((bit & ~num).sum()),
                        "max_abs_diff": float(d64.max()) if d64.size else None},
            "float32_cast": {"numeric_diff": int(num32.sum()), "bit_diff": int(bit32.sum()),
                             "signed_zero_only": int((bit32 & ~num32).sum()),
                             "f64_numeric_diff_vanished": int((num & ~num32).sum()),
                             "max_abs_diff": float(d32.max()) if d32.size else None},
            "nan_transitions": {"both_nan": int((an & vn).sum()),
                                "both_nan_payload_bit_diff": int((an & vn & (ua != uv)).sum()),
                                "nan_to_finite": int((an & ~vn).sum()), "finite_to_nan": int((~an & vn).sum())}}


def pred_diffs(a, b):
    num, bit = a != b, a.view("<u4") != b.view("<u4")
    d = np.abs(b.astype(np.float64) - a.astype(np.float64))
    return {"rows": int(a.size), "numeric_diff": int(num.sum()), "bit_diff": int(bit.sum()),
            "signed_zero_only": int((bit & ~num).sum()), "max_abs_diff": float(d.max()),
            "bytes_equal": a.tobytes() == b.tobytes()}


def interaction(keys, p):
    """Per-row Y11-Y10-Y01+Y00 in float64 from float32 predictions (dict state -> '<f4' array)."""
    y = {s: p[s].astype(np.float64) for s in STATES}
    inter = y["combined"] - y["finite_only"] - y["missing_only"] + y["baseline"]
    num = {s: p[s] != p["baseline"] for s in STATES[1:]}
    bit = {s: p[s].view("<u4") != p["baseline"].view("<u4") for s in STATES[1:]}
    changed = num["finite_only"] | num["missing_only"] | num["combined"]
    nz = inter != 0
    main = num["finite_only"] | num["missing_only"]
    rows = [{"row_key": list(keys[i]), "scores": {s: float(p[s][i]) for s in STATES},
             "delta_vs_baseline": {s: float(y[s][i] - y["baseline"][i]) for s in STATES[1:]},
             "bit_diff_vs_baseline": {s: bool(bit[s][i]) for s in STATES[1:]},
             "interaction": float(inter[i])} for i in np.flatnonzero(changed | nz)]
    return {"formula": "Y11 - Y10 - Y01 + Y00, float64 from float32 predictions",
            "nonzero_count": int(nz.sum()), "max_abs": float(np.abs(inter).max()),
            "changed_rows_numeric": int(changed.sum()),
            "changed_rows_by_state": {s: int(num[s].sum()) for s in STATES[1:]},
            "bit_only_rows_by_state": {s: int((bit[s] & ~num[s]).sum()) for s in STATES[1:]},
            "pure_interaction_rows": int((nz & ~main).sum()),
            "additive_changed_rows": int((changed & ~nz).sum()),
            "per_row_scope": "union of rows numerically changed in 10/01/11 or with nonzero interaction; "
                             "all other rows have interaction exactly 0",
            "per_row": rows}


# ---------------------------------------------------------------- compute / outputs
def _f32(pb, n, what):
    _req(isinstance(pb, (bytes, bytearray)) and len(pb) == 4 * n, f"{what}: prediction bytes length invalid")
    arr = np.frombuffer(bytes(pb), dtype="<f4").copy()
    _req(bool(np.isfinite(arr).all()), f"{what}: non-finite prediction")
    return arr


def compute(ctx, predict_fn):
    """Endpoints must reproduce prior bytes exactly BEFORE any hybrid is scored."""
    states, construction = build_states(ctx["B"], ctx["T"])
    n, pb = states["baseline"].shape[0], {}
    for s, prior in (("baseline", ctx["base_pred"]), ("combined", ctx["tanh_pred"])):
        pb[s] = bytes(predict_fn(states[s]))
        _f32(pb[s], n, s)
        _req(pb[s] == prior, f"{s}: prediction bytes differ from prior report; refusing hybrid effects")
    for s in ("finite_only", "missing_only"):
        pb[s] = bytes(predict_fn(states[s]))
        _f32(pb[s], n, s)
    return states, construction, pb


def predict_state(model, mat, feature_names, xgb):
    import pandas as pd
    frame = pd.DataFrame(mat, columns=list(feature_names), copy=True)
    _req(np.ascontiguousarray(frame.to_numpy(dtype=np.float64)).tobytes() == mat.tobytes(),
         "DataFrame construction changed input bits")
    return bytes(replay.predict_checks(model, frame, list(variants.ITERATION_RANGE), np, xgb))


def build_outputs(ctx, meta, states, construction, pb):
    info, base, tanh = ctx["info"], ctx["base_report"], ctx["tanh_report"]
    keys, fn, n = info["row_keys"], info["feature_names"], info["shape"][0]
    p = {s: _f32(pb[s], n, s) for s in STATES}
    common = {"operation": OPERATION, "mask_rule": MASK_RULE,
              "inputs": {"manifest_sha256": meta["manifest_sha256"], "files": meta["files"]},
              "prior_reports": {r["variant"]: {"predictions_sha256": r["predictions_sha256"],
                                               "matrix_sha256": r["matrix_sha256"]} for r in (base, tanh)},
              "prior_inputs": base["inputs"],
              **{k: base[k] for k in ("model", "reference", "feature_names", "execution", "runtime")},
              "row_keys": keys, "shape": info["shape"]}
    prior = {"baseline": base["predictions_sha256"], "combined": tanh["predictions_sha256"]}
    reports = {}
    for s in STATES:
        nan = np.isnan(states[s])
        reports[s] = {"schema": STATE_SCHEMA, "status": "successful", "state": s, "factor_config": FACTORS[s],
                      **common, "matrix_file": "matrix.bin", "matrix_dtype": "<f8", "matrix_order": "C",
                      "matrix_sha256": sha256_hex(states[s].tobytes()), "nan_count": int(nan.sum()),
                      "predictions_dtype": "<f4", "predictions_sha256": sha256_hex(pb[s]),
                      "predictions": [float(x) for x in p[s]],
                      "reproduces_prior_predictions_sha256": prior.get(s),
                      "checks": {"predict_checks_repeat_and_booster": True, "matrix_no_inf": True,
                                 "predictions_finite": True, "factorial_construction_bitwise": True,
                                 "endpoints_reproduced_before_hybrids": True}}
    comparisons = {s: {"factor_config": FACTORS[s],
                       "matrix_diagnostics": variants.compare_matrices(keys, states["baseline"], keys, states[s], fn),
                       "input_cell_diffs": cell_diffs(states["baseline"], states[s]),
                       "prediction_diffs": pred_diffs(p["baseline"], p[s]),
                       "score_comparison": variants.compare_scores(keys, p["baseline"], keys, p[s])}
                   for s in STATES[1:]}
    endpoint = {f"combined_vs_{s}": {"bytes_equal": pb["combined"] == pb[s],
                                     "numeric_equal": bool(np.array_equal(p["combined"], p[s]))}
                for s in ("finite_only", "missing_only", "baseline")}
    summary = {"schema": SUMMARY_SCHEMA, "status": "successful", "operation": OPERATION,
               "disclaimer": variants.DISCLAIMER, "limitations": LIMITATIONS,
               "selection_rule": variants.SELECTION_RULE, "rank_rule": variants.RANK_RULE,
               "identity": {k: common[k] for k in ("inputs", "prior_reports", "prior_inputs", "model",
                                                   "reference", "feature_names", "execution", "runtime", "shape")},
               "prior_config_differences": ctx["config_differences"], "construction_checks": construction,
               "states": {s: {"factor_config": FACTORS[s], "matrix_sha256": reports[s]["matrix_sha256"],
                              "nan_count": reports[s]["nan_count"],
                              "predictions_sha256": reports[s]["predictions_sha256"]} for s in STATES},
               "endpoint_identity": endpoint, "comparisons_vs_baseline": comparisons,
               "interaction": interaction(keys, p)}
    return reports, summary


def write_outputs(path, states, report_blobs, summary_blob):
    out = variants.create_output_dir(path)  # refuses existing paths
    for s in STATES:
        os.mkdir(os.path.join(out, s))
        variants.write_new(os.path.join(out, s, "matrix.bin"), states[s].tobytes())
    for s in STATES:
        variants.write_new(os.path.join(out, s, "report.json"), report_blobs[s])
    variants.write_new(os.path.join(out, "summary.json"), summary_blob)  # last: completeness marker
    return out


def run(args):
    _req(not os.path.lexists(args.output), f"output path already exists (refusing): {args.output}")
    meta, blobs = load_manifest(args.manifest, args.expected_manifest_sha256)
    ctx = parse_inputs(blobs, meta["files"])
    import xgboost as xgb
    model, execution = variants.load_model(ctx["model_bytes"], ctx["pkg"], replay, xgb)  # bytearray, 166, [0,166]
    _req(_jsonish(execution) == ctx["base_report"]["execution"], "execution/config differs from prior reports")
    _req(_jsonish(variants.runtime_versions()) == ctx["base_report"]["runtime"],
         "runtime/image versions differ from prior reports")
    fn = ctx["info"]["feature_names"]
    states, construction, pb = compute(ctx, lambda m: predict_state(model, m, fn, xgb))
    reports, summary = build_outputs(ctx, meta, states, construction, pb)
    rblobs = {s: variants.dumps_strict(r) for s, r in reports.items()}
    sblob = variants.dumps_strict(summary)  # all serialization before any output is created
    out = write_outputs(args.output, states, rblobs, sblob)
    it = summary["interaction"]
    lines = [f"{s}: matrix={reports[s]['matrix_sha256'][:12]} pred={reports[s]['predictions_sha256'][:12]}"
             for s in STATES]
    lines += [f"{s} vs baseline: pred_numeric_diff={c['prediction_diffs']['numeric_diff']} "
              f"bit_diff={c['prediction_diffs']['bit_diff']}" for s, c in summary["comparisons_vs_baseline"].items()]
    lines.append(f"interaction: nonzero={it['nonzero_count']} max_abs={it['max_abs']}")
    lines.append(f"endpoint: {json.dumps(summary['endpoint_identity'], sort_keys=True)}")
    lines.append(f"summary: {os.path.join(out, 'summary.json')}")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fixed-model 2x2 preprocessing factor isolation (no retraining).")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--expected-manifest-sha256", required=True)
    ap.add_argument("--output", required=True, help="NEW output directory (must not exist)")
    args = ap.parse_args(argv)
    try:
        lines = run(args)
    except (VariantError, replay.ReplayError) as exc:
        print(f"FAILED (fail-closed): {getattr(exc, 'phase', 'factors')}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
