#!/usr/bin/env python3
"""Offline DataFrame cache equivalence and missing-value audit.

Supported runtimes (same source):
  * Python 3.7 / NumPy 1.19.5 / pandas 0.24.2   (isolated legacy container)
  * Python 3.11 / NumPy 1.26.4 / pandas 2.2.3   (pyarrow only for read_parquet)

Only numpy and pandas are imported.  No models, strategies, databases or network.
"""
import argparse
import hashlib
import io
import json
import math
import os
import pickle
import platform
import re
import sys

import numpy as np
import pandas as pd

FORMAT_VERSION = 1
META_NAME = "meta.json"
VALUES_NAME = "values.bin"
BYTE_ORDER = "little"
VALUE_LAYOUT = "row-major-float64"
DIAGNOSE_INDEX_NAMES = ["stock_id", "date"]
MAX_EXAMPLES = 5
_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")
_FLOAT64 = np.dtype("float64")
_AXIS_KEYS = {"structure", "nlevels", "names", "level_dtypes", "labels"}
_META_REQUIRED = {"format_version", "byte_order", "value_layout", "shape", "column_dtypes",
                  "index", "columns", "values_sha256", "metadata_sha256"}
_META_ALLOWED = _META_REQUIRED | {"info"}


class AuditError(Exception):
    """Clean, user-facing validation / integrity / IO error."""


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _json_text(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=True)


def _reject_constant(name):
    raise AuditError("non-finite JSON constant %s is not allowed" % name)


def _metadata_digest(meta):
    """sha256 of canonical JSON of the metadata without its own digest field."""
    body = {k: v for k, v in meta.items() if k != "metadata_sha256"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True)
    return _sha256(text.encode("ascii"))


# ---------------------------------------------------------------- labels ---

def _encode_label(value, where, allow_none=False):
    """Typed JSON encoding so that 1 / "1" / 1.0 / Timestamp never collapse."""
    if value is None:
        if allow_none:
            return {"t": "none"}
        raise AuditError("%s: null label (None) is not allowed" % where)
    if value is pd.NaT:
        raise AuditError("%s: null label (NaT) is not allowed" % where)
    if isinstance(value, (bool, np.bool_)):
        raise AuditError("%s: boolean labels are not supported" % where)
    if isinstance(value, pd.Timestamp):
        if value.tzinfo is not None:
            raise AuditError("%s: timezone-aware Timestamp %s is not supported" % (where, value))
        return {"t": "timestamp_ns", "v": int(value.value)}
    if isinstance(value, (int, np.integer)):
        return {"t": "int", "v": int(value)}
    if isinstance(value, str):
        return {"t": "str", "v": str(value)}
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if not math.isfinite(number):
            raise AuditError("%s: non-finite float label %r is not allowed" % (where, number))
        return {"t": "float", "v": number.hex()}
    raise AuditError("%s: unsupported label type %s" % (where, type(value).__name__))


def _label_key(item, where, allow_none=False):
    """Validate one typed label read from untrusted metadata; return a hashable key."""
    if isinstance(item, dict):
        kind = item.get("t")
        if kind == "none" and allow_none and set(item) == {"t"}:
            return ("none",)
        if set(item) == {"t", "v"}:
            value = item["v"]
            if kind in ("int", "timestamp_ns") and _is_int(value):
                return (kind, value)
            if kind == "str" and isinstance(value, str):
                return (kind, value)
            if kind == "float" and isinstance(value, str):
                try:
                    number = float.fromhex(value)
                except (ValueError, OverflowError):
                    number = float("nan")
                if math.isfinite(number):
                    return (kind, number.hex())
    raise AuditError("%s: invalid typed label %r" % (where, item))


def _encode_axis(axis, where):
    nlevels = int(axis.nlevels)
    levels = [axis.get_level_values(i) for i in range(nlevels)]
    per_level = [[_encode_label(v, "%s level %d" % (where, i)) for v in level]
                 for i, level in enumerate(levels)]
    return {
        "structure": "MultiIndex" if isinstance(axis, pd.MultiIndex) else "Index",
        "nlevels": nlevels,
        "names": [_encode_label(n, "%s name" % where, allow_none=True) for n in axis.names],
        "level_dtypes": [str(level.dtype) for level in levels],
        "labels": [list(entry) for entry in zip(*per_level)],
    }


def _validate_axis(desc, where, count):
    if not isinstance(desc, dict) or set(desc) != _AXIS_KEYS:
        raise AuditError("%s: axis descriptor must have exactly keys %s" % (where, sorted(_AXIS_KEYS)))
    nlevels = desc["nlevels"]
    if desc["structure"] not in ("Index", "MultiIndex") or not _is_int(nlevels) or nlevels < 1 \
            or (desc["structure"] == "Index" and nlevels != 1):
        raise AuditError("%s: invalid structure/nlevels" % where)
    names, dtypes, labels = desc["names"], desc["level_dtypes"], desc["labels"]
    if not isinstance(names, list) or len(names) != nlevels:
        raise AuditError("%s: names must be a list of length nlevels" % where)
    for i, name in enumerate(names):
        _label_key(name, "%s.names[%d]" % (where, i), allow_none=True)
    if not isinstance(dtypes, list) or len(dtypes) != nlevels or not all(isinstance(d, str) for d in dtypes):
        raise AuditError("%s: level_dtypes must be a list of nlevels strings" % where)
    if not isinstance(labels, list) or len(labels) != count:
        raise AuditError("%s: expected %d labels according to declared shape" % (where, count))
    keys = []
    for pos, entry in enumerate(labels):
        if not isinstance(entry, list) or len(entry) != nlevels:
            raise AuditError("%s.labels[%d]: must be a list of %d typed labels" % (where, pos, nlevels))
        keys.append(tuple(_label_key(item, "%s.labels[%d]" % (where, pos)) for item in entry))
    if len(set(keys)) != count:
        raise AuditError("%s: labels are not unique" % where)
    return keys


# ----------------------------------------------------------------- export ---

def _validate_frame(frame):
    if not isinstance(frame, pd.DataFrame):
        raise AuditError("input must be a pandas.DataFrame, got %s" % type(frame).__name__)
    if frame.shape[0] == 0 or frame.shape[1] == 0:
        raise AuditError("frame must be non-empty, got shape %r" % (tuple(frame.shape),))
    if not frame.columns.is_unique:
        raise AuditError("column labels must be unique")
    if not frame.index.is_unique:
        raise AuditError("row labels (index) must be unique")
    for where, axis in (("index", frame.index), ("columns", frame.columns)):
        for level in range(axis.nlevels):
            if bool(np.asarray(pd.isnull(axis.get_level_values(level))).any()):
                raise AuditError("%s level %d contains null labels" % (where, level))
    bad = [(str(c), str(dt)) for c, dt in zip(frame.columns, frame.dtypes)
           if not (isinstance(dt, np.dtype) and dt == _FLOAT64)]
    if bad:
        raise AuditError("all data columns must be NumPy float64 (no casting); offending: %s" % bad[:10])


def export_frame(frame, output_directory, info=None):
    """Write meta.json + values.bin into a NEW directory; return the metadata dict."""
    _validate_frame(frame)
    meta = {
        "format_version": FORMAT_VERSION,
        "byte_order": BYTE_ORDER,
        "value_layout": VALUE_LAYOUT,
        "shape": [int(frame.shape[0]), int(frame.shape[1])],
        "column_dtypes": [str(dt) for dt in frame.dtypes],
        "index": _encode_axis(frame.index, "index"),
        "columns": _encode_axis(frame.columns, "columns"),
    }
    values = np.ascontiguousarray(frame.values)
    if values.dtype != _FLOAT64:
        raise AuditError("unexpected consolidated dtype %s" % values.dtype)
    raw = values.astype("<f8", copy=False).tobytes(order="C")  # bit-preserving
    meta["values_sha256"] = _sha256(raw)
    if info is not None:
        meta["info"] = info
    meta["metadata_sha256"] = _metadata_digest(meta)
    text = _json_text(meta)
    try:
        os.makedirs(output_directory)
    except FileExistsError:
        raise AuditError("output directory already exists (refusing to overwrite): %s" % output_directory)
    with open(os.path.join(output_directory, VALUES_NAME), "xb") as handle:
        handle.write(raw)
    with open(os.path.join(output_directory, META_NAME), "x", encoding="utf-8") as handle:
        handle.write(text + "\n")
    return meta


# ---------------------------------------------------------------- compare ---

def _validate_meta(meta, where):
    if not isinstance(meta, dict):
        raise AuditError("%s: metadata must be a JSON object" % where)
    missing, unknown = _META_REQUIRED - set(meta), set(meta) - _META_ALLOWED
    if missing or unknown:
        raise AuditError("%s: metadata keys invalid (missing %s, unknown %s)"
                         % (where, sorted(missing), sorted(unknown)))
    if not _is_int(meta["format_version"]) or meta["format_version"] != FORMAT_VERSION:
        raise AuditError("%s: unsupported format_version %r" % (where, meta["format_version"]))
    if meta["byte_order"] != BYTE_ORDER or meta["value_layout"] != VALUE_LAYOUT:
        raise AuditError("%s: unsupported byte_order/value_layout" % where)
    for key in ("values_sha256", "metadata_sha256"):
        if not isinstance(meta[key], str) or not _HEX64.match(meta[key]):
            raise AuditError("%s: %s must be 64 lowercase hex characters" % (where, key))
    if meta["metadata_sha256"] != _metadata_digest(meta):
        raise AuditError("%s: metadata_sha256 mismatch (meta.json modified or corrupt)" % where)
    shape = meta["shape"]
    if not (isinstance(shape, list) and len(shape) == 2 and all(_is_int(v) and v > 0 for v in shape)):
        raise AuditError("%s: shape must be two positive integers" % where)
    dtypes = meta["column_dtypes"]
    if not isinstance(dtypes, list) or len(dtypes) != shape[1] or any(d != "float64" for d in dtypes):
        raise AuditError("%s: column_dtypes must list 'float64' for every column" % where)
    if "info" in meta and not isinstance(meta["info"], dict):
        raise AuditError("%s: info must be an object" % where)
    return {"index": _validate_axis(meta["index"], where + " index", shape[0]),
            "columns": _validate_axis(meta["columns"], where + " columns", shape[1])}


def _load_snapshot(directory):
    meta_path, values_path = os.path.join(directory, META_NAME), os.path.join(directory, VALUES_NAME)
    if not os.path.isfile(meta_path) or not os.path.isfile(values_path):
        raise AuditError("%s: snapshot must contain regular files %s and %s" % (directory, META_NAME, VALUES_NAME))
    try:
        with open(meta_path, "r", encoding="utf-8") as handle:
            meta = json.load(handle, parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuditError("%s: meta.json is not valid JSON: %s" % (directory, exc))
    keys = _validate_meta(meta, directory)
    rows, cols = meta["shape"]
    expected = rows * cols * 8
    actual = os.path.getsize(values_path)
    if actual != expected:
        raise AuditError("%s: values.bin has %d bytes but shape %dx%d requires %d (truncated or corrupt)"
                         % (directory, actual, rows, cols, expected))
    with open(values_path, "rb") as handle:
        raw = handle.read(expected + 1)
    if len(raw) != expected:
        raise AuditError("%s: values.bin length changed while reading" % directory)
    if _sha256(raw) != meta["values_sha256"]:
        raise AuditError("%s: values.bin sha256 mismatch (corrupt or tampered)" % directory)
    return {"meta": meta, "keys": keys,
            "bits": np.frombuffer(raw, dtype="<u8").reshape(rows, cols),
            "values": np.frombuffer(raw, dtype="<f8").reshape(rows, cols)}


def _label_difference(axis, left_labels, right_labels, lk, rk):
    first = next((i for i, (a, b) in enumerate(zip(lk, rk)) if a != b), min(len(lk), len(rk)))
    order_only = len(lk) == len(rk) and set(lk) == set(rk)
    return {"field": axis + ".labels", "kind": "order_only" if order_only else "labels_differ",
            "left_count": len(lk), "right_count": len(rk), "first_mismatch_position": first,
            "left_at_mismatch": left_labels[first] if first < len(left_labels) else None,
            "right_at_mismatch": right_labels[first] if first < len(right_labels) else None}


def _metadata_differences(left, right):
    lm, rm = left["meta"], right["meta"]
    diffs = []
    for key in ("format_version", "shape", "column_dtypes"):
        if lm[key] != rm[key]:
            diffs.append({"field": key, "left": lm[key], "right": rm[key]})
    for axis in ("index", "columns"):
        for key in ("structure", "nlevels", "names", "level_dtypes"):
            if lm[axis][key] != rm[axis][key]:
                diffs.append({"field": "%s.%s" % (axis, key), "left": lm[axis][key], "right": rm[axis][key]})
        if left["keys"][axis] != right["keys"][axis]:
            diffs.append(_label_difference(axis, lm[axis]["labels"], rm[axis]["labels"],
                                           left["keys"][axis], right["keys"][axis]))
    return diffs


def _numeric_comparison(left, right):
    lv, rv, lb, rb = left["values"], right["values"], left["bits"], right["bits"]
    lnan, rnan = np.isnan(lv), np.isnan(rv)
    both_nan = lnan & rnan
    numeric_diff = ~((lv == rv) | both_nan)          # -0.0 == 0.0, NaN == NaN (same cell)
    bits_diff = lb != rb
    finite = np.isfinite(lv) & np.isfinite(rv)
    max_diff = None
    if finite.any():
        with np.errstate(over="ignore", invalid="ignore"):
            candidate = float(np.max(np.abs(lv[finite] - rv[finite])))
        max_diff = candidate if math.isfinite(candidate) else None
    examples = [{"row": int(r), "column": int(c), "left_bits": "0x%016x" % int(lb[r, c]),
                 "right_bits": "0x%016x" % int(rb[r, c]), "numeric_equal": not bool(numeric_diff[r, c])}
                for r, c in np.argwhere(bits_diff)[:MAX_EXAMPLES]]
    return {"numeric_equal": not bool(numeric_diff.any()),
            "raw_bits_equal": not bool(bits_diff.any()),
            "nan_mask_equal": bool(np.array_equal(lnan, rnan)),
            "differing_numeric_cells": int(numeric_diff.sum()),
            "differing_non_nan_bits": int((bits_diff & ~both_nan).sum()),
            "differing_nan_payload_cells": int((bits_diff & both_nan).sum()),
            "max_abs_finite_difference": max_diff,
            "cell_examples": examples}


def compare_snapshots(left_directory, right_directory):
    """Compare two verified snapshots positionally (no alignment, no pickle)."""
    left, right = _load_snapshot(left_directory), _load_snapshot(right_directory)
    differences = _metadata_differences(left, right)
    report = {"metadata_equal": not differences, "differences": differences,
              "numeric_comparable": left["meta"]["shape"] == right["meta"]["shape"],
              "numeric_equal": False, "raw_bits_equal": False, "nan_mask_equal": False,
              "differing_numeric_cells": None, "differing_non_nan_bits": None,
              "differing_nan_payload_cells": None, "max_abs_finite_difference": None, "cell_examples": []}
    if report["numeric_comparable"]:
        report.update(_numeric_comparison(left, right))
    report["exact_bits_ready"] = bool(report["metadata_equal"] and report["raw_bits_equal"])
    report["status"] = "equal" if report["metadata_equal"] and report["numeric_equal"] else "different"
    report["interpretation"] = (
        "status=equal means metadata_equal AND numeric_equal (NaN==NaN at the same cell, -0.0==0.0). "
        "Byte identity requires exact_bits_ready=true. Cells are compared by position; any label, "
        "order, name or dtype difference makes status=different. info is informational only.")
    for side, directory, snap in (("left", left_directory, left), ("right", right_directory, right)):
        meta = snap["meta"]
        report[side] = {"path": directory, "shape": meta["shape"], "values_sha256": meta["values_sha256"],
                        "metadata_sha256": meta["metadata_sha256"], "info": meta.get("info")}
    return report


# --------------------------------------------------------------- diagnose ---

def _name_list(value, what):
    if not isinstance(value, (list, tuple)) or not value or not all(isinstance(v, str) for v in value):
        raise AuditError("%s must be a non-empty list of strings" % what)
    if len(set(value)) != len(value):
        raise AuditError("%s contains duplicate names" % what)
    return [str(v) for v in value]


def _ns_iso(ns):
    return pd.Timestamp(int(ns)).isoformat()


def _transform_stats(x, legacy, stable):
    l_nan, l_fin, s_fin = np.isnan(legacy), np.isfinite(legacy), np.isfinite(stable)
    both = l_fin & s_fin
    with np.errstate(all="ignore"):
        diff = np.abs(legacy - stable)
    return {"before_inf": int(np.isinf(x).sum()),
            "after_nan": int(l_nan.sum()),
            "after_inf": int(np.isinf(legacy).sum()),
            "finite_input_to_nan": int((np.isfinite(x) & l_nan).sum()),
            "affected_rows": int((~l_fin).any(axis=1).sum()),
            "rows_with_nan": int(l_nan.any(axis=1).sum()),
            "stable_after_nan": int(np.isnan(stable).sum()),
            "stable_after_inf": int(np.isinf(stable).sum()),
            "finite_value_differences": int((both & (legacy != stable)).sum()),
            "max_abs_finite_difference": float(diff[both].max()) if both.any() else None,
            "legacy_nan_converted_to_finite": int((l_nan & s_fin).sum()),
            "fill_minus_1_1_changed_cells": int(l_nan.sum()),
            "fill_minus_1_1_changed_rows": int(l_nan.any(axis=1).sum())}


def diagnose_frame(frame, feature_names, gate_features):
    """Diagnostics only: never modifies the input or fills/writes strategy data."""
    features = _name_list(feature_names, "feature_names")
    gates = _name_list(gate_features, "gate_features")
    _validate_frame(frame)
    if frame.columns.nlevels != 1:
        raise AuditError("diagnose requires single-level column labels")
    if list(frame.index.names) != DIAGNOSE_INDEX_NAMES:
        raise AuditError("index.names must be %r, got %r" % (DIAGNOSE_INDEX_NAMES, list(frame.index.names)))
    date_level = frame.index.get_level_values("date")
    if not (isinstance(date_level.dtype, np.dtype) and date_level.dtype.kind == "M"):
        raise AuditError("date level must be naive datetime64, got %s" % date_level.dtype)
    outside = [f for f in features if f not in set(gates)]
    if outside:
        raise AuditError("feature_names must be a subset of gate_features; not in gates: %s" % outside)
    available = set(frame.columns)
    missing = [c for c in gates if c not in available]
    if missing:
        raise AuditError("columns missing from frame: %s" % missing)

    gate_values = np.array(frame[gates].values, dtype=np.float64)  # private copy
    position = {name: i for i, name in enumerate(gates)}
    model_values = gate_values[:, [position[f] for f in features]]
    gate_nan = np.isnan(gate_values)
    gate_keep = ~gate_nan.any(axis=1)                      # legacy dropna: Inf is not NaN
    model_keep = ~np.isnan(model_values).any(axis=1)
    extra = model_keep & ~gate_keep

    date_ns = np.asarray(date_level.values).astype("datetime64[ns]").astype(np.int64)
    unique_ns, inverse = np.unique(date_ns, return_inverse=True)   # sorted dates
    counts = [np.bincount(inverse[mask], minlength=len(unique_ns))
              for mask in (np.ones(len(date_ns), dtype=bool), gate_keep, model_keep, extra)]
    per_date = [{"date": _ns_iso(ns), "date_ns": int(ns), "raw": int(counts[0][i]),
                 "gate_kept": int(counts[1][i]), "model_only_kept": int(counts[2][i]),
                 "extra_excluded": int(counts[3][i])} for i, ns in enumerate(unique_ns)]
    surviving = np.nonzero(counts[1])[0]
    first_ns = int(unique_ns[surviving[0]]) if len(surviving) else None
    before_first = None if first_ns is None else date_ns < first_ns

    gate_columns = []
    for j, name in enumerate(gates):
        col_nan = gate_nan[:, j]
        present = ~col_nan
        gate_columns.append({
            "column": name, "model_feature": name in set(features),
            "raw_missing": int(col_nan.sum()), "raw_inf": int(np.isinf(gate_values[:, j]).sum()),
            "missing_on_extra_excluded_rows": int((col_nan & extra).sum()),
            "missing_on_gate_excluded_rows": int((col_nan & ~gate_keep).sum()),
            "available_before_first_surviving_date":
                None if before_first is None else int((present & before_first).sum()),
            "first_available_date": _ns_iso(date_ns[present].min()) if present.any() else None})

    x = model_values[gate_keep]
    with np.errstate(all="ignore"):
        pos, neg = np.exp(x), np.exp(-x)
        legacy = (pos - neg) / (pos + neg)
        stable = np.tanh(x)
    per_feature = []
    for j, name in enumerate(features):
        stats = _transform_stats(x[:, j:j + 1], legacy[:, j:j + 1], stable[:, j:j + 1])
        stats["feature"] = name
        per_feature.append(stats)
    return {
        "feature_names": features, "gate_features": gates,
        "rows": {"raw": int(len(date_ns)), "gate_kept": int(gate_keep.sum()),
                 "model_only_kept": int(model_keep.sum()), "extra_excluded": int(extra.sum())},
        "first_surviving_date": None if first_ns is None else _ns_iso(first_ns),
        "per_date": per_date, "gate_columns": gate_columns,
        "legacy_transform": {"row_basis": "gate_kept", "rows_evaluated": int(x.shape[0]),
                             "aggregate": _transform_stats(x, legacy, stable), "per_feature": per_feature},
    }


# -------------------------------------------------------------------- CLI ---

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise AuditError("invalid arguments: %s" % message)


def _build_parser():
    parser = _Parser(prog="cache_audit.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command")
    sub.required = True
    exp = sub.add_parser("export", allow_abbrev=False)
    exp.add_argument("--input", required=True)
    exp.add_argument("--format", required=True, choices=("pickle", "parquet"))
    exp.add_argument("--expected-sha256", required=True)
    exp.add_argument("--output", required=True)
    exp.add_argument("--allow-trusted-data-pickle", action="store_true")
    cmp_ = sub.add_parser("compare", allow_abbrev=False)
    cmp_.add_argument("--left", required=True)
    cmp_.add_argument("--right", required=True)
    diag = sub.add_parser("diagnose", allow_abbrev=False)
    for name in ("--input", "--expected-sha256", "--contract", "--output"):
        diag.add_argument(name, required=True)
    return parser


def _read_verified(path, expected):
    """Read the whole file into memory and verify sha256 BEFORE any deserialization."""
    expected = expected.strip().lower()
    if not _HEX64.match(expected):
        raise AuditError("--expected-sha256 must be 64 hex characters")
    if not os.path.isfile(path):
        raise AuditError("input is not a regular file: %s" % path)
    with open(path, "rb") as handle:
        data = handle.read()
    actual = _sha256(data)
    if actual != expected:
        raise AuditError("input sha256 mismatch (expected %s, got %s); refusing to deserialize" % (expected, actual))
    return data, actual


def _load_trusted_pickle_bytes(data):
    # Deserializes the already hash-verified in-memory bytes (no re-read => no TOCTOU).
    return pickle.loads(data)


def _load_parquet_bytes(data):
    if len(data) < 12 or data[:4] != b"PAR1" or data[-4:] != b"PAR1":
        raise AuditError("input is not a Parquet file (missing PAR1 magic)")
    return pd.read_parquet(io.BytesIO(data))


def _environment():
    env = {"python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__}
    pyarrow = sys.modules.get("pyarrow")
    env["pyarrow"] = getattr(pyarrow, "__version__", None)
    return env


def _cmd_export(args):
    if os.path.lexists(args.output):
        raise AuditError("output already exists (refusing to overwrite): %s" % args.output)
    if args.format == "pickle" and not args.allow_trusted_data_pickle:
        raise AuditError("pickle input requires --allow-trusted-data-pickle (trusted, hash-pinned "
                         "DataFrame inside an isolated container only)")
    data, digest = _read_verified(args.input, args.expected_sha256)
    frame = _load_trusted_pickle_bytes(data) if args.format == "pickle" else _load_parquet_bytes(data)
    info = {"source_format": args.format, "input_sha256": digest, "environment": _environment()}
    meta = export_frame(frame, args.output, info=info)
    return 0, {"status": "exported", "output": args.output, "shape": meta["shape"],
               "values_sha256": meta["values_sha256"], "metadata_sha256": meta["metadata_sha256"], "info": info}


def _cmd_compare(args):
    report = compare_snapshots(args.left, args.right)
    return (0 if report["status"] == "equal" else 2), report


def _cmd_diagnose(args):
    if os.path.lexists(args.output):
        raise AuditError("output already exists (refusing to overwrite): %s" % args.output)
    try:
        with open(args.contract, "r", encoding="utf-8") as handle:
            contract = json.load(handle, parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuditError("contract is not valid JSON: %s" % exc)
    if not isinstance(contract, dict) or "feature_names" not in contract or "gate_features" not in contract:
        raise AuditError("contract must be an object with feature_names and gate_features")
    data, digest = _read_verified(args.input, args.expected_sha256)
    report = diagnose_frame(_load_parquet_bytes(data), contract["feature_names"], contract["gate_features"])
    report["input_sha256"] = digest
    report["source_format"] = "parquet"
    text = _json_text(report)
    with open(args.output, "x", encoding="utf-8") as handle:
        handle.write(text + "\n")
    return 0, report


_COMMANDS = {"export": _cmd_export, "compare": _cmd_compare, "diagnose": _cmd_diagnose}


def main(argv=None):
    try:
        args = _build_parser().parse_args(argv)
        code, payload = _COMMANDS[args.command](args)
    except AuditError as exc:
        code, payload = 2, {"status": "error", "error": str(exc)}
    except Exception as exc:  # clean JSON error, never a traceback
        code, payload = 2, {"status": "error", "error": "%s: %s" % (type(exc).__name__, exc)}
    sys.stdout.write(_json_text(payload) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
