#!/usr/bin/env python3
"""Strict checker for an already-prepared monthly model-input matrix.

Scope: validates a frozen, prepared binary feature matrix (little-endian
float64, row-major) against a caller-trusted contract and a package
manifest, plus SHA-256 identities of frozen source artifacts.

It does NOT run any model, does NOT recompute preprocessing, does NOT
verify point-in-time availability, and never deserializes artifacts
(they may be pickles; they are only read as bytes and hashed).
Python 3.11+, standard library only.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import stat
import struct
import sys

CHECKER_VERSION = "1.0.0"
SCHEMA_VERSION = 1
BASELINE_MODE = "legacy_compatibility"
MATRIX_DTYPE = "<f8"
NAN_POLICIES = ("allow", "reject")
CONTRACT_FIELDS = (
    "schema_version", "baseline_mode", "feature_names", "gate_features",
    "matrix_dtype", "preprocessing_id", "nan_policy", "artifacts",
)
SHARED_FIELDS = CONTRACT_FIELDS[1:]
PACKAGE_FIELDS = ("schema_version",) + SHARED_FIELDS + ("row_keys", "shape", "matrix_sha256")
OPTIONAL_FIELDS = ("description",)
MAX_ITEM_ERRORS = 20
_CHUNK = 1 << 20
_HEX64 = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

LIMITS = (
    "Prepared-input validation only: no model inference, no training, no trading.",
    "Preprocessing is not recomputed; matching preprocessing_id/metadata does not prove the transformation was actually applied.",
    "Row dates are legacy signal labels, not verified publication timestamps; point-in-time availability is not established.",
    "Artifact SHA-256 values identify bytes only; they are not proof of provenance. The contract is a caller-trusted reference.",
    "NaN values are counted, never filled or replaced; no dtype conversion is performed.",
)


# ---------------------------------------------------------------- JSON ----
def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant {name} is not allowed")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"JSON number {text} overflows float64")
    return value


def load_json(data):
    """Parse JSON strictly: duplicate keys, NaN/Infinity and overflow fail."""
    text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data
    return json.loads(text, object_pairs_hook=_no_duplicates,
                      parse_constant=_reject_constant, parse_float=_finite_float)


# ------------------------------------------------------------- helpers ----
def _is_int(x):
    return type(x) is int  # bool is rejected on purpose


def _is_hex64(x):
    return isinstance(x, str) and _HEX64.fullmatch(x) is not None


def _short(x, limit=120):
    text = repr(x)
    return text if len(text) <= limit else text[:limit] + "..."


def _strict_eq(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_eq(a[k], b[k]) for k in a)
    return a == b


def _extend_capped(errs, items):
    errs.extend(items[:MAX_ITEM_ERRORS])
    if len(items) > MAX_ITEM_ERRORS:
        errs.append(f"... {len(items) - MAX_ITEM_ERRORS} more similar error(s) omitted")


def _canonical_sha256(obj):
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _base_report():
    return {
        "status": "fail", "errors": [],
        "checker": "check_input", "checker_version": CHECKER_VERSION,
        "schema_version": SCHEMA_VERSION,
        "row_count": None, "feature_count": None,
        "nan_count": None, "inf_count": None,
        "matrix_sha256": None, "matrix_byte_length": None,
        "contract_sha256": None,
        "model_executed": False, "preprocessing_recomputed": False,
        "point_in_time_verified": False,
        "limits": list(LIMITS),
    }


# ----------------------------------------------------------- contract ----
def _check_fields(obj, required, where, errs):
    if not isinstance(obj, dict):
        errs.append(f"{where}: expected a JSON object, got {type(obj).__name__}")
        return False
    allowed = set(required) | set(OPTIONAL_FIELDS)
    unknown = [k for k in obj if k not in allowed]
    if unknown:
        errs.append(f"{where}: unknown field(s) {_short(unknown)}; only {list(required)} plus 'description' are allowed")
    missing = [k for k in required if k not in obj]
    if missing:
        errs.append(f"{where}: missing required field(s) {missing}")
    if "description" in obj and not isinstance(obj["description"], str):
        errs.append(f"{where}.description: must be a string")
    return True


def _check_schema_version(value, where, errs):
    if not (_is_int(value) and value == SCHEMA_VERSION):
        errs.append(f"{where}.schema_version: must be the integer {SCHEMA_VERSION} (not bool/str/float), got {_short(value)}")


def _check_names(value, where, errs):
    if not isinstance(value, list) or not value:
        errs.append(f"{where}: must be a non-empty ordered JSON array of strings")
        return None
    seen, problems = set(), []
    for i, name in enumerate(value):
        if not isinstance(name, str) or not name:
            problems.append(f"{where}[{i}]: must be a non-empty string, got {_short(name)}")
        elif name in seen:
            problems.append(f"{where}[{i}]: duplicate name {name!r}; names must be unique")
        else:
            seen.add(name)
    _extend_capped(errs, problems)
    return None if problems else value


def _validate_contract(c, errs):
    start = len(errs)
    if not _check_fields(c, CONTRACT_FIELDS, "contract", errs):
        return False
    if "schema_version" in c:
        _check_schema_version(c["schema_version"], "contract", errs)
    if "baseline_mode" in c and not (isinstance(c["baseline_mode"], str) and c["baseline_mode"] == BASELINE_MODE):
        errs.append(f"contract.baseline_mode: only {BASELINE_MODE!r} is supported, got {_short(c['baseline_mode'])}; "
                    "strict point-in-time claims cannot be verified by this checker and are rejected")
    feats = _check_names(c["feature_names"], "contract.feature_names", errs) if "feature_names" in c else None
    gates = _check_names(c["gate_features"], "contract.gate_features", errs) if "gate_features" in c else None
    if feats is not None and gates is not None:
        gate_set = set(gates)
        outside = [f for f in feats if f not in gate_set]
        if outside:
            errs.append(f"contract.feature_names: {_short(outside)} not in gate_features; gate columns must be a superset of model features")
    if "matrix_dtype" in c and not (isinstance(c["matrix_dtype"], str) and c["matrix_dtype"] == MATRIX_DTYPE):
        errs.append(f"contract.matrix_dtype: only {MATRIX_DTYPE!r} (little-endian IEEE754 float64) is supported, "
                    f"got {_short(c['matrix_dtype'])}; float32/big-endian are not accepted")
    if "preprocessing_id" in c and not (isinstance(c["preprocessing_id"], str) and c["preprocessing_id"]):
        errs.append("contract.preprocessing_id: must be a non-empty string")
    if "nan_policy" in c and not (isinstance(c["nan_policy"], str) and c["nan_policy"] in NAN_POLICIES):
        errs.append(f"contract.nan_policy: must be one of {list(NAN_POLICIES)}, got {_short(c['nan_policy'])}")
    if "artifacts" in c:
        arts = c["artifacts"]
        if not isinstance(arts, dict) or not arts:
            errs.append("contract.artifacts: must be a non-empty object of logical_name -> lowercase 64-hex SHA-256")
        else:
            for name, digest in arts.items():
                if not isinstance(name, str) or not name:
                    errs.append(f"contract.artifacts: artifact names must be non-empty strings, got {_short(name)}")
                if not _is_hex64(digest):
                    errs.append(f"contract.artifacts[{name!r}]: must be a lowercase 64-hex SHA-256, got {_short(digest)}")
    return len(errs) == start


# ------------------------------------------------------------ package ----
def _row_key_problem(item):
    if not isinstance(item, list) or len(item) != 2:
        return f"must be a [date, stock_id] array of length 2, got {_short(item)}"
    date, stock = item
    if not isinstance(date, str) or _DATE.fullmatch(date) is None:
        return f"date {_short(date)} must be a string in strict YYYY-MM-DD form"
    try:
        datetime.date.fromisoformat(date)
    except ValueError:
        return f"date {date!r} is not a real calendar date"
    if not isinstance(stock, str) or not stock:
        return f"stock_id must be a non-empty string, got {_short(stock)}"
    return None


def _check_row_keys(value, errs):
    where = "package.row_keys"
    if not isinstance(value, list) or not value:
        errs.append(f"{where}: must be a non-empty array of [date, stock_id]")
        return None
    problems, keys = [], []
    for i, item in enumerate(value):
        problem = _row_key_problem(item)
        if problem:
            problems.append(f"{where}[{i}]: {problem}")
        else:
            keys.append((item[0], item[1]))
    if not problems:
        seen = set()
        for i, key in enumerate(keys):
            if key in seen:
                problems.append(f"{where}[{i}]: duplicate key {list(key)!r}; (date, stock_id) must be unique")
            elif i and key < keys[i - 1]:
                problems.append(f"{where}[{i}]: {list(key)!r} is out of order after {list(keys[i - 1])!r}; rows must be "
                                "ascending by date then stock_id (code-point order); the checker never reorders rows")
            seen.add(key)
    _extend_capped(errs, problems)
    return None if problems else keys


def _mismatch_message(field, got, expected):
    msg = f"package.{field}: must exactly equal contract.{field}"
    if (isinstance(got, list) and isinstance(expected, list) and len(got) == len(expected)
            and all(isinstance(x, str) for x in got + expected) and sorted(got) == sorted(expected)):
        return msg + " (same entries in a different order; the checker never reorders columns)"
    return msg + f" (got {_short(got)}, expected {_short(expected)})"


def _validate_package(p, contract, errs):
    """Return declared (rows, features) if shape is structurally valid."""
    if not _check_fields(p, PACKAGE_FIELDS, "package", errs):
        return None, None
    if "schema_version" in p:
        _check_schema_version(p["schema_version"], "package", errs)
    if contract is None:
        errs.append("package: fields shared with the contract were not compared because the contract is invalid")
    else:
        for field in SHARED_FIELDS:
            if field in p and not _strict_eq(p[field], contract[field]):
                errs.append(_mismatch_message(field, p[field], contract[field]))
    keys = _check_row_keys(p["row_keys"], errs) if "row_keys" in p else None
    rows = feats = None
    if "shape" in p:
        shape = p["shape"]
        if isinstance(shape, list) and len(shape) == 2 and all(_is_int(x) and x > 0 for x in shape):
            rows, feats = shape
            if keys is not None and rows != len(keys):
                errs.append(f"package.shape: row_count {rows} != len(row_keys) {len(keys)}")
            if contract is not None and feats != len(contract["feature_names"]):
                errs.append(f"package.shape: feature_count {feats} != len(feature_names) {len(contract['feature_names'])}")
        else:
            errs.append(f"package.shape: must be [row_count, feature_count] of positive integers "
                        f"(booleans are not integers), got {_short(shape)}")
    if "matrix_sha256" in p and not _is_hex64(p["matrix_sha256"]):
        errs.append(f"package.matrix_sha256: must be a lowercase 64-hex SHA-256, got {_short(p['matrix_sha256'])}")
    return rows, feats


# ------------------------------------------------- matrix / artifacts ----
def _check_matrix(report, matrix, package, rows, feats, contract):
    errs = report["errors"]
    if not isinstance(matrix, (bytes, bytearray)):
        errs.append(f"matrix: expected raw bytes, got {type(matrix).__name__}")
        return
    data = bytes(matrix)
    actual = hashlib.sha256(data).hexdigest()
    report["matrix_sha256"], report["matrix_byte_length"] = actual, len(data)
    declared = package.get("matrix_sha256") if isinstance(package, dict) else None
    if _is_hex64(declared) and declared != actual:
        errs.append(f"package.matrix_sha256: does not match SHA-256 of matrix bytes (declared {declared}, actual {actual})")
    if rows is None:
        errs.append("matrix: byte layout not checked because package.shape is missing or invalid")
        return
    expected = rows * feats * 8
    if len(data) != expected:
        kind = "truncated" if len(data) < expected else "has trailing bytes"
        errs.append(f"matrix: byte length {len(data)} != rows*features*8 = {expected} ({kind}); "
                    "expected contiguous row-major little-endian float64 '<f8'; float32 or partial files are not accepted")
        return
    nan_count = inf_count = 0
    first_inf = None
    for i, (value,) in enumerate(struct.iter_unpack("<d", data)):
        if value != value:
            nan_count += 1
        elif math.isinf(value):
            inf_count += 1
            if first_inf is None:
                first_inf = i
    report["nan_count"], report["inf_count"] = nan_count, inf_count
    if inf_count:
        errs.append(f"matrix: {inf_count} infinite value(s) (+/-Inf), first at row {first_inf // feats}, "
                    f"column {first_inf % feats}; Inf is rejected under every nan_policy")
    if contract is not None and contract["nan_policy"] == "reject" and nan_count:
        errs.append(f"matrix: {nan_count} NaN value(s) found but nan_policy is 'reject'; NaN is never filled by this checker")


def _check_artifacts(errs, hashes, contract):
    if not isinstance(hashes, dict):
        errs.append(f"artifact_hashes: expected an object of name -> SHA-256, got {type(hashes).__name__}")
        return
    for name, digest in hashes.items():
        if not isinstance(name, str) or not name:
            errs.append(f"artifact_hashes: invalid artifact name {_short(name)}")
        if not _is_hex64(digest):
            errs.append(f"artifact_hashes[{_short(name)}]: must be a lowercase 64-hex SHA-256")
    if contract is None:
        return
    expected = contract["artifacts"]
    missing = [n for n in expected if n not in hashes]
    extra = [n for n in hashes if n not in expected]
    changed = [n for n in expected if n in hashes and _is_hex64(hashes[n]) and hashes[n] != expected[n]]
    if missing:
        errs.append(f"artifact_hashes: missing artifact(s) {_short(missing)} required by contract")
    if extra:
        errs.append(f"artifact_hashes: unexpected artifact(s) {_short(extra)} not in contract")
    if changed:
        errs.append(f"artifact_hashes: hash mismatch for {_short(changed)}; supplied bytes differ from the frozen contract")


def validate(contract, package, matrix, artifact_hashes):
    """Validate prepared inputs; pure function, no filesystem access."""
    report = _base_report()
    errs = report["errors"]
    try:
        contract_ok = _validate_contract(contract, errs)
        ref = contract if contract_ok else None
        if contract_ok:
            report["contract_sha256"] = _canonical_sha256(contract)
        rows, feats = _validate_package(package, ref, errs)
        report["row_count"], report["feature_count"] = rows, feats
        _check_matrix(report, matrix, package, rows, feats, ref)
        _check_artifacts(errs, artifact_hashes, ref)
    except Exception as exc:  # safety net: never report pass on surprises
        errs.append(f"internal: unexpected {type(exc).__name__} during validation; treated as failure")
    report["status"] = "fail" if errs else "pass"
    return report


# ----------------------------------------------------------------- CLI ----
class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _UsageError(message)


def _open_regular(path):
    handle = open(path, "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OSError(f"{path!r} is not a regular file")
    return handle


def _read_file(path, label, errs):
    try:
        with _open_regular(path) as handle:
            return handle.read()
    except OSError as exc:
        errs.append(f"{label}: cannot read {path!r}: {exc.strerror or exc}")
        return None


def _hash_file(path, label, errs):
    digest = hashlib.sha256()
    try:
        with _open_regular(path) as handle:
            for chunk in iter(lambda: handle.read(_CHUNK), b""):
                digest.update(chunk)
    except OSError as exc:
        errs.append(f"{label}: cannot read {path!r}: {exc.strerror or exc}")
        return None
    return digest.hexdigest()


def _load_json_file(path, label, errs, file_hashes):
    raw = _read_file(path, label, errs)
    if raw is None:
        return None
    file_hashes[label] = hashlib.sha256(raw).hexdigest()
    try:
        return load_json(raw)
    except (ValueError, RecursionError) as exc:
        errs.append(f"{label}: invalid JSON in {path!r}: {exc}")
        return None


def _single(values, flag, errs):
    if len(values) != 1:
        errs.append(f"usage: {flag} must be given exactly once (got {len(values)})")
        return None
    return values[0]


def _run(argv):
    parser = _Parser(prog="check_input.py", allow_abbrev=False,
                     description="Validate a prepared model-input matrix (no inference, no preprocessing).")
    for flag in ("--contract", "--package", "--matrix"):
        parser.add_argument(flag, action="append", required=True, metavar="PATH")
    parser.add_argument("--artifact", action="append", default=[], metavar="NAME=PATH",
                        help="repeat once for every contract artifact; files are only hashed")
    args = parser.parse_args(argv)
    errs, file_hashes, artifact_paths = [], {}, {}
    contract_path = _single(args.contract, "--contract", errs)
    package_path = _single(args.package, "--package", errs)
    matrix_path = _single(args.matrix, "--matrix", errs)
    if not args.artifact:
        errs.append("usage: --artifact NAME=PATH is required for every contract artifact")
    for spec in args.artifact:
        name, sep, path = spec.partition("=")
        if not sep or not name or not path:
            errs.append(f"usage: --artifact {spec!r}: expected NAME=PATH")
        elif name in artifact_paths:
            errs.append(f"usage: --artifact {name!r}: duplicate artifact name")
        else:
            artifact_paths[name] = path
    contract = package = matrix = None
    if contract_path is not None:
        contract = _load_json_file(contract_path, "contract", errs, file_hashes)
    if package_path is not None:
        package = _load_json_file(package_path, "package", errs, file_hashes)
    if matrix_path is not None:
        matrix = _read_file(matrix_path, "matrix", errs)
    hashes = {name: _hash_file(path, f"artifact {name!r}", errs) for name, path in artifact_paths.items()}
    if errs:
        report = _base_report()
        report["errors"] = errs
    else:
        report = validate(contract, package, matrix, hashes)
    report["input_file_sha256"] = file_hashes
    return report


def main(argv=None):
    try:
        report = _run(argv)
    except _UsageError as exc:
        report = _base_report()
        report["errors"] = [f"usage: {exc}"]
    except Exception as exc:  # no tracebacks; never claim pass
        report = _base_report()
        report["errors"] = [f"internal: unexpected {type(exc).__name__}: {exc}"]
    if report["errors"]:
        report["status"] = "fail"
    sys.stdout.write(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) + "\n")
    return 0 if report["status"] == "pass" else 2


if __name__ == "__main__":
    sys.exit(main())
