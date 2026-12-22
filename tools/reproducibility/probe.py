#!/usr/bin/env python3
"""XGBoost CPU numeric reproducibility probe (synthetic fixture only).

Not a trading strategy. Uses no database, no pickle, no source data, no network.
Writes one JSON report (--output) plus JSON model files next to it.

Exit codes: 0 = all checks passed, 1 = a check failed (see report "reasons"),
2 = usage / output-path problem (report may not be written).
Python 3.7+ compatible; requires numpy, pandas, xgboost inside the image.
"""
import argparse
import hashlib
import importlib
import json
import os
import platform
import sys
import traceback

SCHEMA = "xgb-numeric-repro-probe/1"
GENERATOR_VERSION = 1

# Synthetic calendar and ids (not real tickers). Row order: period-major,
# stock order as listed inside each period.
DATES = [
    "2021-01-29", "2021-02-26", "2021-03-31", "2021-04-30", "2021-05-31",
    "2021-06-30", "2021-07-30", "2021-08-31", "2021-09-30", "2021-10-29",
]
STOCK_IDS = ["X01", "X02", "X03", "X04", "X05", "X06", "X07", "X08"]
N_TRAIN_PERIODS = 6  # remaining 4 periods x 8 stocks are the test set
FEATURE_NAMES = ["feat_0", "feat_1", "feat_2", "feat_3", "feat_4", "feat_5"]

TRAIN_PARAMS = {
    "objective": "reg:squarederror",
    "tree_method": "hist",
    "seed": 20240101,
    "nthread": 1,
    "max_bin": 64,
    "max_depth": 3,
    "min_child_weight": 1.0,
    "gamma": 0.0,
    "eta": 0.25,
    "subsample": 1.0,
    "colsample_bytree": 1.0,
    "base_score": 0.5,
    "reg_lambda": 1.0,
    "reg_alpha": 0.0,
    "verbosity": 1,
}
NUM_BOOST_ROUND = 24

THREAD_ENV = [
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "PYTHONHASHSEED",
    "CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES",
]
CORE_MODULES = ["numpy", "pandas", "xgboost"]
OPTIONAL_MODULES = ["scipy", "sklearn", "optuna", "talib"]


class ContractError(Exception):
    pass


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def keys_hash(keys):
    return sha256_bytes("\n".join(keys).encode("utf-8"))


def canonical_hash(obj):
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(text.encode("utf-8"))


def safe_num(x):
    x = float(x)
    if x != x or x in (float("inf"), float("-inf")):
        return repr(x)
    return x


def try_import(name, imports):
    try:
        mod = importlib.import_module(name)
    except Exception as exc:  # optional failures must not stop the probe
        imports[name] = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        return None
    imports[name] = {"ok": True, "version": str(getattr(mod, "__version__", "unknown")),
                     "file": getattr(mod, "__file__", None)}
    return mod


def collect_env():
    affinity = None
    if hasattr(os, "sched_getaffinity"):
        affinity = sorted(os.sched_getaffinity(0))
    return {
        "python_version": sys.version,
        "python_version_info": list(sys.version_info[:3]),
        "implementation": platform.python_implementation(),
        "executable": sys.executable,
        "machine": platform.machine(),
        "platform": platform.platform(),
        "byteorder": sys.byteorder,
        "cpu_count": os.cpu_count(),
        "affinity_cpus": affinity,
        "hash_randomization_flag": sys.flags.hash_randomization,
        "thread_env": dict((k, os.environ.get(k)) for k in THREAD_ENV),
    }


# ---------------------------------------------------------------- fixture

def fixture_rows():
    """Integer arithmetic only; every value is k/8 or k/64 (exact in float32)."""
    rows = []
    for p, date in enumerate(DATES):
        for s, sid in enumerate(STOCK_IDS):
            raw = []
            for j in range(len(FEATURE_NAMES)):
                raw.append(((p + 1) * (3 + 2 * j) + (s + 1) * (5 + j * j) + 7 * j + p * s) % 17)
            feats = [(v - 8) / 8.0 for v in raw]
            y_int = 3 * raw[0] - 2 * raw[1] + (raw[2] * raw[3]) % 11 + (p * 31 + s * 17) % 13
            rows.append((date, sid, feats, y_int / 64.0))
    return rows


def validate_contract(np, X, y, keys, names, n_rows):
    if not (isinstance(X, np.ndarray) and X.dtype.str == "<f4"):
        raise ContractError("features must be little-endian float32")
    if not (isinstance(y, np.ndarray) and y.dtype.str == "<f4"):
        raise ContractError("labels must be little-endian float32")
    if X.ndim != 2 or X.shape != (n_rows, len(FEATURE_NAMES)) or not X.flags.c_contiguous:
        raise ContractError("feature matrix shape/layout mismatch: %r" % (X.shape,))
    if y.shape != (n_rows,):
        raise ContractError("label shape mismatch: %r" % (y.shape,))
    if not bool(np.isfinite(X).all()):
        raise ContractError("non-finite feature value")
    if not bool(np.isfinite(y).all()):
        raise ContractError("non-finite label value")
    if len(keys) != n_rows or not all(isinstance(k, str) for k in keys):
        raise ContractError("sample key count/type mismatch")
    if len(set(keys)) != len(keys):
        raise ContractError("duplicate sample key")
    if list(names) != FEATURE_NAMES or len(set(names)) != len(names):
        raise ContractError("feature_names differ from contract (order matters)")


def build_fixture(np, checks, reasons):
    rows = fixture_rows()
    n = len(rows)
    feats = [r[2] for r in rows]
    labels = [r[3] for r in rows]
    X = np.ascontiguousarray(np.array(feats, dtype=np.float32), dtype="<f4")
    y = np.ascontiguousarray(np.array(labels, dtype=np.float32), dtype="<f4")
    keys = [r[0] + "|" + r[1] for r in rows]

    exact = all(float(X[i, j]) == feats[i][j] for i in range(n) for j in range(X.shape[1])) \
        and all(float(y[i]) == labels[i] for i in range(n))
    checks["fixture_exact_float32"] = {"passed": exact}
    if not exact:
        reasons.append("fixture values not exactly representable after float32 conversion")

    validate_contract(np, X, y, keys, FEATURE_NAMES, n)  # raises -> probe fails
    checks["fixture_contract"] = {"passed": True}

    # Negative self-tests: the validator must reject each corruption.
    neg = {}
    bad_x = X.copy(); bad_x[0, 0] = np.nan
    bad_xi = X.copy(); bad_xi[1, 2] = np.inf
    bad_y = y.copy(); bad_y[3] = -np.inf
    dup = list(keys); dup[1] = dup[0]
    perm = list(reversed(FEATURE_NAMES))
    cases = [
        ("nan_feature", (bad_x, y, keys, FEATURE_NAMES)),
        ("inf_feature", (bad_xi, y, keys, FEATURE_NAMES)),
        ("inf_label", (X, bad_y, keys, FEATURE_NAMES)),
        ("duplicate_key", (X, y, dup, FEATURE_NAMES)),
        ("permuted_feature_names", (X, y, keys, perm)),
        ("float64_features", (X.astype(np.float64), y, keys, FEATURE_NAMES)),
    ]
    for label, args in cases:
        try:
            validate_contract(np, args[0], args[1], args[2], args[3], n)
            neg[label] = {"rejected": False}
            reasons.append("contract validator accepted corrupted input: %s" % label)
        except ContractError as exc:
            neg[label] = {"rejected": True, "message": str(exc)}
    checks["contract_negative_selftests"] = neg

    n_train = N_TRAIN_PERIODS * len(STOCK_IDS)
    info = {
        "generator_version": GENERATOR_VERSION,
        "row_order": "period-major; stock order as listed within each period",
        "dates": DATES,
        "stock_ids": STOCK_IDS,
        "train_dates": DATES[:N_TRAIN_PERIODS],
        "test_dates": DATES[N_TRAIN_PERIODS:],
        "n_train_rows": n_train,
        "n_test_rows": n - n_train,
        "feature_names": list(FEATURE_NAMES),
        "feature_names_sha256": canonical_hash(list(FEATURE_NAMES)),
        "features_dtype": X.dtype.str,
        "features_shape": list(X.shape),
        "labels_dtype": y.dtype.str,
        "labels_shape": list(y.shape),
        "features_sha256": sha256_bytes(X.tobytes()),
        "labels_sha256": sha256_bytes(y.tobytes()),
        "keys_sha256": keys_hash(keys),
        "test_keys_sha256": keys_hash(keys[n_train:]),
    }
    info["fixture_sha256"] = canonical_hash(info)
    return {"X": X, "y": y, "keys": keys, "rows": rows, "n_train": n_train, "info": info}


# ---------------------------------------------------------------- xgboost

def compare_preds(np, a, b):
    a = np.ascontiguousarray(a, dtype="<f4")
    b = np.ascontiguousarray(b, dtype="<f4")
    if a.shape != b.shape:
        return {"passed": False, "bitwise_equal": False, "reason": "shape %r vs %r" % (a.shape, b.shape)}
    diff = np.abs(a.astype(np.float64) - b.astype(np.float64))
    bitwise = a.tobytes() == b.tobytes()
    return {"passed": bitwise, "bitwise_equal": bitwise,
            "max_abs_diff": safe_num(diff.max()) if diff.size else 0.0,
            "n_diff": int((a.view(np.uint32) != b.view(np.uint32)).sum())}


def model_json_info(path):
    with open(path, "rb") as f:
        data = f.read()
    info = {"path": os.path.basename(path), "sha256_informational_only": sha256_bytes(data)}
    try:
        doc = json.loads(data.decode("utf-8"))
        info["valid_json"] = True
        info["json_version_field"] = doc.get("version")
    except Exception as exc:
        info["valid_json"] = False
        info["error"] = "%s: %s" % (type(exc).__name__, exc)
    return info


def run_xgb(np, pd, xgb, fx, prefix, report):
    checks, reasons = report["checks"], report["reasons"]
    X, y, n_train = fx["X"], fx["y"], fx["n_train"]
    Xtr = np.ascontiguousarray(X[:n_train])
    ytr = np.ascontiguousarray(y[:n_train])

    def dm(data, label=None, names=FEATURE_NAMES):
        return xgb.DMatrix(data, label=label, feature_names=list(names), nthread=1)

    def train():
        return xgb.train(dict(TRAIN_PARAMS), dm(Xtr, ytr), num_boost_round=NUM_BOOST_ROUND)

    def load(path):
        booster = xgb.Booster(params={"nthread": 1}, model_file=path)
        booster.set_param({"nthread": 1})
        return booster

    bst1 = train()
    p1a = bst1.predict(dm(X))
    p1b = bst1.predict(dm(X))
    checks["prediction_dtype_shape"] = {
        "passed": p1a.dtype == np.float32 and p1a.shape == (X.shape[0],),
        "dtype": str(p1a.dtype), "shape": list(p1a.shape)}
    checks["predictions_finite"] = {"passed": bool(np.isfinite(p1a).all())}

    path1, path2 = prefix + ".train1.model.json", prefix + ".train2.model.json"
    bst1.save_model(path1)
    loaded1 = load(path1)
    p1_loaded = loaded1.predict(dm(X))

    bst2 = train()
    p2 = bst2.predict(dm(X))
    bst2.save_model(path2)
    p2_loaded = load(path2).predict(dm(X))

    checks["repeat_inference_same_model"] = compare_preds(np, p1a, p1b)
    checks["save_load_roundtrip_train1"] = compare_preds(np, p1a, p1_loaded)
    checks["retrain_twice"] = compare_preds(np, p1a, p2)
    checks["save_load_roundtrip_train2"] = compare_preds(np, p2, p2_loaded)
    report["artifacts"] = {"train1": model_json_info(path1), "train2": model_json_info(path2),
                           "note": "model bytes may differ across versions (metadata); "
                                   "numeric equality is judged on predictions"}
    for key in ("train1", "train2"):
        if not report["artifacts"][key]["valid_json"]:
            reasons.append("saved model %s is not valid JSON" % key)

    loaded_names = getattr(loaded1, "feature_names", None)
    checks["loaded_model_feature_names"] = {
        "passed": loaded_names is not None and list(loaded_names) == FEATURE_NAMES,
        "value": None if loaded_names is None else list(loaded_names),
        "note": "Missing or reordered model feature names fail the contract."}

    # pandas path: same columns/order/dtype/bytes and same predictions.
    df = pd.DataFrame(X, columns=list(FEATURE_NAMES))
    df_vals = np.ascontiguousarray(df.values, dtype="<f4")
    pd_check = {
        "columns_ok": list(df.columns) == FEATURE_NAMES,
        "dtypes_ok": all(str(t) == "float32" for t in df.dtypes),
        "bytes_ok": sha256_bytes(df_vals.tobytes()) == fx["info"]["features_sha256"],
    }
    pd_pred = compare_preds(np, p1a, bst1.predict(xgb.DMatrix(df, nthread=1)))
    pd_check["prediction"] = pd_pred
    pd_check["passed"] = pd_check["columns_ok"] and pd_check["dtypes_ok"] and \
        pd_check["bytes_ok"] and pd_pred["passed"]
    checks["pandas_dataframe_path"] = pd_check

    # xgboost must refuse a DMatrix whose feature order differs from the model.
    perm = list(reversed(range(X.shape[1])))
    try:
        bst1.predict(dm(np.ascontiguousarray(X[:, perm]), names=[FEATURE_NAMES[i] for i in perm]))
        checks["xgb_rejects_permuted_features"] = {"passed": False}
    except Exception as exc:
        checks["xgb_rejects_permuted_features"] = {
            "passed": True, "error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}

    for name, res in sorted(checks.items()):
        if isinstance(res, dict) and res.get("passed") is False:
            reasons.append("check failed: %s" % name)

    preds = []
    for i in range(n_train, X.shape[0]):
        date, sid = fx["rows"][i][0], fx["rows"][i][1]
        preds.append({"key": fx["keys"][i], "date": date, "stock_id": sid,
                      "pred": float(p1a[i]),
                      "pred_f32_hex": np.ascontiguousarray(p1a[i:i + 1], dtype="<f4").tobytes().hex()})
    report["predictions"] = preds


def xgb_meta(xgb):
    meta = {}
    fn = getattr(xgb, "build_info", None)
    if callable(fn):
        try:
            meta["build_info"] = fn()
        except Exception as exc:
            meta["build_info_error"] = "%s: %s" % (type(exc).__name__, exc)
    else:
        meta["build_info"] = None
        meta["build_info_note"] = "xgboost.build_info not available in this version"
    fn = getattr(xgb, "get_config", None)
    if callable(fn):
        try:
            meta["global_config"] = fn()
        except Exception as exc:
            meta["global_config_error"] = "%s: %s" % (type(exc).__name__, exc)
    return meta


# ---------------------------------------------------------------- driver

def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, allow_nan=False, default=str)
        f.write("\n")
    os.replace(tmp, path)


def run(report, prefix, out):
    report["environment"] = collect_env()
    for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        if os.environ.get(k) != "1":
            report["warnings"].append("%s is not '1'" % k)
    imports = report["imports"]
    mods = [try_import(m, imports) for m in CORE_MODULES]
    if any(m is None for m in mods):
        report["reasons"].append("core import failed: %s" %
                                 ", ".join(m for m in CORE_MODULES if not imports[m]["ok"]))
    else:
        np, pd, xgb = mods
        report["xgboost_meta"] = xgb_meta(xgb)
        report["numpy_meta"] = {"float32_str": np.dtype(np.float32).str}
        try:
            fx = build_fixture(np, report["checks"], report["reasons"])
            report["fixture"] = fx["info"]
            run_xgb(np, pd, xgb, fx, prefix, report)
        except ContractError as exc:
            report["reasons"].append("fixture contract error: %s" % exc)
        except Exception as exc:
            report["reasons"].append("core check error: %s: %s" % (type(exc).__name__, exc))
            report["traceback"] = traceback.format_exc()
    # Checkpoint before optional imports: if one crashes the interpreter, the
    # report on disk still says the run is incomplete (fail closed).
    report["status"] = "fail"
    report["reasons"].append("incomplete: optional imports not finished")
    write_json(out, report)
    report["reasons"].pop()
    for m in OPTIONAL_MODULES:
        try_import(m, imports)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Synthetic XGBoost CPU numeric reproducibility probe")
    ap.add_argument("--output", required=True, help="report JSON path (must not exist)")
    args = ap.parse_args(argv)
    out = os.path.abspath(args.output)
    prefix = os.path.splitext(out)[0]
    if not os.path.isdir(os.path.dirname(out)):
        print("output directory does not exist: %s" % os.path.dirname(out), file=sys.stderr)
        return 2
    for p in (out, prefix + ".train1.model.json", prefix + ".train2.model.json"):
        if os.path.exists(p):
            print("refusing to overwrite existing file: %s" % p, file=sys.stderr)
            return 2

    report = {"schema": SCHEMA, "status": "fail", "reasons": [], "warnings": [],
              "imports": {}, "checks": {},
              "train": {"api": "xgboost.train", "params": dict(TRAIN_PARAMS),
                        "num_boost_round": NUM_BOOST_ROUND}}
    try:
        run(report, prefix, out)
    except Exception as exc:
        report["reasons"].append("unexpected error: %s: %s" % (type(exc).__name__, exc))
        report["traceback"] = traceback.format_exc()
    report["status"] = "ok" if not report["reasons"] else "fail"
    try:
        write_json(out, report)
    except Exception as exc:
        print("cannot write report: %s" % exc, file=sys.stderr)
        return 2
    print("status=%s report=%s" % (report["status"], out))
    for r in report["reasons"]:
        print("reason: %s" % r, file=sys.stderr)
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
