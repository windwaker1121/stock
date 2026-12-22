#!/usr/bin/env python3
"""Replay a trusted synthetic JSON model in another runtime; never retrain.

The model must match the train1 artifact hash in its original successful probe
report. No pickle loading. The output can be checked with compare.py.
"""
import argparse
import json
import os
import sys

import compare
import probe


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    if os.path.exists(args.output):
        parser.error("output already exists")
    report = {"schema": probe.SCHEMA, "mode": "reference-model-inference",
              "status": "fail", "reasons": [], "warnings": [], "imports": {},
              "checks": {}, "environment": probe.collect_env()}
    try:
        baseline, baseline_hash = compare.load_report(args.baseline, "baseline")
        compare.validate_report(baseline, "baseline")
        with open(args.model, "rb") as stream:
            model_bytes = stream.read()
        model_hash = probe.sha256_bytes(model_bytes)
        if model_hash != baseline["artifacts"]["train1"]["sha256_informational_only"]:
            raise ValueError("model does not match baseline train1 artifact")
        if not isinstance(json.loads(model_bytes.decode("utf-8")), dict):
            raise ValueError("reference model must be a JSON object")
        modules = [probe.try_import(name, report["imports"]) for name in probe.CORE_MODULES]
        if any(module is None for module in modules):
            raise ValueError("core import failed")
        np, _, xgb = modules
        fixture = probe.build_fixture(np, report["checks"], report["reasons"])
        if fixture["info"] != baseline["fixture"]:
            raise ValueError("synthetic fixture differs from original baseline")
        report["fixture"] = fixture["info"]
        report["train"] = baseline["train"]  # provenance only; no training in this run
        report["xgboost_meta"] = probe.xgb_meta(xgb)
        report["reference"] = {"baseline_report_sha256": baseline_hash,
                               "model_sha256": model_hash, "trained_here": False}
        model = xgb.Booster(params={"nthread": 1}, model_file=args.model)
        model.set_param({"nthread": 1})
        if model.feature_names != probe.FEATURE_NAMES:
            raise ValueError("reference model feature names mismatch")
        matrix = xgb.DMatrix(fixture["X"], feature_names=probe.FEATURE_NAMES, nthread=1)
        predictions = model.predict(matrix)
        if predictions.dtype != np.float32 or predictions.shape != fixture["y"].shape:
            raise ValueError("prediction dtype/shape mismatch")
        if not bool(np.isfinite(predictions).all()):
            raise ValueError("non-finite prediction")
        check = probe.compare_preds(np, predictions, model.predict(matrix))
        report["checks"]["repeat_reference_inference"] = check
        if not check["passed"]:
            raise ValueError("reference inference is not repeatable")
        report["predictions"] = [
            {"key": fixture["keys"][i], "date": row[0], "stock_id": row[1],
             "pred": float(predictions[i])}
            for i, row in enumerate(fixture["rows"]) if i >= fixture["n_train"]
        ]
        report["status"] = "ok" if not report["reasons"] else "fail"
    except Exception as error:
        report["reasons"].append("%s: %s" % (type(error).__name__, error))
    probe.write_json(os.path.abspath(args.output), report)
    print("status=%s report=%s" % (report["status"], args.output))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
