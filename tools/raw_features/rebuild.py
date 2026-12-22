#!/usr/bin/env python3
"""Rebuild 18 *candidate* price features from raw close prices.

This is candidate tooling only. It does NOT prove point-in-time correctness or
legacy-cache provenance, and it never loads models or original strategy code.

CLI:
  python rebuild.py --prices price.csv --prices-sha256 HEX \
      --request request.json --request-sha256 HEX --output NEW_DIR [--require-pit]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd

REQUEST_SCHEMA = "price-feature-request/1"
REPORT_SCHEMA = "price-feature-report/1"
STATUS = "rebuilt_candidate_pit_unverified"
MODES = ("candidate_legacy", "ascending")
NUMERIC = ("open", "close", "high", "low", "volume", "pe", "pn", "dy")
COLUMNS = ("stock_id", "date") + NUMERIC
HEADER = ",".join(COLUMNS).encode("ascii")
NULL_TOKENS = ["\\N", "NaN"]  # literal backslash-N is the only NULL marker
FEATURES = (
    "acc5", "acc10", "acc20", "acc60", "acc120", "acc240",
    "bias5", "bias10", "bias20", "bias60", "bias120", "bias240",
    "rsv", "rsv10", "rsv20", "rsv60", "rsv120", "rsv240",
)
REQUEST_KEYS = frozenset(
    {"schema", "start_date", "mode", "selected_stocks", "sample_dates", "claims"})
CLAIM_KEYS = frozenset({"point_in_time_verified", "cache_provenance_verified"})
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
HEX_RE = re.compile(r"[0-9a-fA-F]{64}")
MODE_NOTES = {
    "candidate_legacy": "candidate only: no explicit sort; row order is whatever "
                        "pd.DataFrame(dict_of_series) produced; not proven to match the legacy cache",
    "ascending": "corrected candidate: explicit sort_index(ascending=True) before ffill; "
                 "differs from source behaviour by design",
}


class CliError(Exception):
    """Error reported as stderr JSON {error, detail}. exit 2 = invalid input."""

    def __init__(self, code: str, detail: str, exit_code: int = 2):
        super().__init__(detail)
        self.code, self.detail, self.exit_code = code, detail, exit_code


@dataclass(frozen=True)
class CsvScan:
    size: int
    newlines: int
    commas: int
    ends_with_newline: bool
    empty_field: bool
    doubled_quote: bool


@dataclass(frozen=True)
class Prices:
    """Validated snapshot: one contiguous block per stock, dates strictly descending."""
    stock_ids: tuple
    starts: np.ndarray
    ends: np.ndarray
    dates: np.ndarray  # datetime64[ns]
    close: np.ndarray  # float64
    stats: dict


# ----------------------------------------------------------------- helpers
def is_iso_date(value) -> bool:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _d(ts) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


def value_counts(values) -> dict:
    a = np.asarray(values, dtype=np.float64)
    nan, pos, neg = (int(f(a).sum()) for f in (np.isnan, np.isposinf, np.isneginf))
    return {"finite": int(a.size) - nan - pos - neg, "nan": nan, "posinf": pos, "neginf": neg}


def index_direction(idx: pd.Index) -> str:
    if len(idx) <= 1:
        return "trivial"
    if idx.is_monotonic_increasing:
        return "strictly_ascending" if idx.is_unique else "ascending_with_duplicates"
    if idx.is_monotonic_decreasing:
        return "strictly_descending" if idx.is_unique else "descending_with_duplicates"
    return "non_monotonic"


def frame_summary(frame: pd.DataFrame) -> dict:
    idx = frame.index
    values = frame.to_numpy(dtype=np.float64)
    has = len(idx) > 0
    return {
        "rows": len(idx),
        "columns": int(frame.shape[1]),
        "index_direction": index_direction(idx),
        "first_date": _d(idx[0]) if has else None,
        "last_date": _d(idx[-1]) if has else None,
        "min_date": _d(idx.min()) if has else None,
        "max_date": _d(idx.max()) if has else None,
        "all_nan_columns": int(np.isnan(values).all(axis=0).sum()),
        "cells": value_counts(values),
    }


def dump_json(obj, compact: bool = False) -> bytes:
    if compact:
        text = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
    else:
        text = json.dumps(obj, sort_keys=True, indent=2, allow_nan=False)
    return (text + "\n").encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ----------------------------------------------------------------- request
def parse_request(raw: bytes) -> dict:
    def fail(detail):
        raise CliError("invalid_request", detail)

    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                fail("duplicate JSON key")
            out[key] = value
        return out

    def bad_constant(_name):
        fail("non-finite JSON number")

    def finite_float(text):
        value = float(text)
        if not math.isfinite(value):
            fail("non-finite JSON number")
        return value

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        fail("request is not valid UTF-8")
    try:
        req = json.loads(text, object_pairs_hook=pairs,
                         parse_constant=bad_constant, parse_float=finite_float)
    except (ValueError, RecursionError):
        fail("request is not valid JSON")

    if not isinstance(req, dict) or set(req) != REQUEST_KEYS:
        fail("request keys must be exactly " + ",".join(sorted(REQUEST_KEYS)))
    if req["schema"] != REQUEST_SCHEMA:
        fail("schema must be " + REQUEST_SCHEMA)
    if not isinstance(req["mode"], str) or req["mode"] not in MODES:
        fail("mode must be one of " + ",".join(MODES))
    if not is_iso_date(req["start_date"]):
        fail("start_date must be a valid YYYY-MM-DD date")
    sample = req["sample_dates"]
    if not isinstance(sample, list) or not sample or not all(map(is_iso_date, sample)):
        fail("sample_dates must be a non-empty list of valid YYYY-MM-DD dates")
    if any(a >= b for a, b in zip(sample, sample[1:])):
        fail("sample_dates must be unique and strictly ascending")
    if req["start_date"] > sample[-1]:
        fail("start_date must be <= last sample_date")
    try:
        pd.to_datetime([req["start_date"], *sample], format="%Y-%m-%d")
    except (ValueError, OverflowError):
        fail("request dates outside supported datetime64[ns] range")
    stocks = req["selected_stocks"]
    if (not isinstance(stocks, list) or not stocks
            or not all(isinstance(s, str) and s for s in stocks)
            or len(set(stocks)) != len(stocks)):
        fail("selected_stocks must be a non-empty list of unique non-empty strings")
    claims = req["claims"]
    if (not isinstance(claims, dict) or set(claims) != CLAIM_KEYS
            or any(claims[k] is not False for k in CLAIM_KEYS)):
        fail("claims must contain exactly the two verification flags, both false")
    return req


# ----------------------------------------------------------------- prices CSV
def hash_and_scan(fh, chunk_size: int = 1 << 20):
    """Single streaming pass: sha256 plus cheap byte-level structure counters."""
    digest = hashlib.sha256()
    size = newlines = commas = 0
    empty = doubled = False
    prev = b"\n"  # start of file behaves like start of a line
    while True:
        chunk = fh.read(chunk_size)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
        newlines += chunk.count(b"\n")
        commas += chunk.count(b",")
        window = prev + chunk
        if not empty:
            empty = any(p in window for p in (b",,", b",\n", b",\r", b"\n,", b"\r,"))
        if not doubled:
            doubled = b'""' in window
        prev = chunk[-1:]
    if prev == b",":
        empty = True
    return digest.hexdigest(), CsvScan(size, newlines, commas, prev == b"\n", empty, doubled)


def parse_prices(fh, scan: CsvScan) -> Prices:
    def fail(detail):
        raise CliError("invalid_csv", detail)

    fh.seek(0)
    if fh.readline().rstrip(b"\r\n") != HEADER:
        fail("header must be exactly " + HEADER.decode())
    if scan.empty_field:
        fail("empty field present (empty strings are not allowed)")
    if scan.doubled_quote:
        fail("empty or escaped quoted field present")
    lines = scan.newlines + (0 if scan.ends_with_newline else 1)
    if scan.commas != (len(COLUMNS) - 1) * lines:
        fail("every line must have exactly 10 fields (no blank lines or quoted commas)")
    fh.seek(0)
    try:
        df = pd.read_csv(
            fh, header=0, engine="c", float_precision="round_trip",
            dtype={"stock_id": "category", "date": "category",
                   **dict.fromkeys(NUMERIC, "float64")},
            na_values=dict.fromkeys(NUMERIC, NULL_TOKENS), keep_default_na=False)
    except Exception as exc:  # message may echo values -> only class name
        fail(f"CSV parse failed ({type(exc).__name__}); values not echoed")
    if len(df) != lines - 1:
        fail("parsed row count does not match line count")
    return validate_prices(df)


def validate_prices(df: pd.DataFrame) -> Prices:
    def fail(detail):
        raise CliError("invalid_csv", detail)

    if tuple(df.columns) != COLUMNS:
        fail("columns must be exactly " + ",".join(COLUMNS))
    cats = {}
    for col in ("stock_id", "date"):
        s = df[col]
        if not isinstance(s.dtype, pd.CategoricalDtype):
            s = s.astype("category")
        if s.isna().any() or not all(isinstance(x, str) for x in s.cat.categories):
            fail(f"{col} must be a non-missing string")
        cats[col] = s
    sid, dt = cats["stock_id"], cats["date"]
    names = list(sid.cat.categories)
    if any(not x for x in names):
        fail("stock_id must be non-empty")
    date_names = list(dt.cat.categories)
    if not all(map(is_iso_date, date_names)):
        fail("date must be a valid YYYY-MM-DD date")
    try:
        date_vals = pd.to_datetime(pd.Index(date_names, dtype=object),
                                   format="%Y-%m-%d").to_numpy(dtype="datetime64[ns]")
    except Exception:
        fail("date outside supported range")

    n = len(df)
    dates = date_vals[dt.cat.codes.to_numpy()]
    open_ = df["open"].to_numpy(dtype=np.float64)
    bad_open = int(np.isnan(open_).sum())
    if bad_open:
        fail(f"{bad_open} row(s) with NULL/NaN open")

    codes = sid.cat.codes.to_numpy()
    change = np.flatnonzero(codes[1:] != codes[:-1]) + 1
    starts = np.concatenate(([0], change)).astype(np.int64) if n else np.empty(0, np.int64)
    ends = np.concatenate((change, [n])).astype(np.int64) if n else np.empty(0, np.int64)
    block_codes = codes[starts]
    if len(np.unique(block_codes)) != len(block_codes):
        fail("each stock_id must form exactly one contiguous block")
    ids = tuple(names[c] for c in block_codes)
    if any(a >= b for a, b in zip(ids, ids[1:])):
        fail("stock blocks must be in strictly ascending stock_id string order")
    if n > 1:
        step = np.diff(dates.view(np.int64))
        same_stock = np.ones(n - 1, dtype=bool)
        same_stock[change - 1] = False
        if np.any(step[same_stock] >= 0):
            fail("dates must be strictly descending within each stock (no duplicates)")

    stats = {
        "rows": n,
        "stock_count": len(ids),
        "date_min": _d(dates.min()) if n else None,
        "date_max": _d(dates.max()) if n else None,
        "numeric_values": {c: value_counts(df[c].to_numpy(dtype=np.float64)) for c in NUMERIC},
        "nan_note": "nan counts include the literal \\N NULL marker and NaN",
    }
    close = df["close"].to_numpy(dtype=np.float64, copy=True)  # do not pin the float block
    return Prices(ids, starts, ends, dates, close, stats)


# ----------------------------------------------------------------- numerics
def build_close_frame(prices: Prices, start_date: str, selected_stocks, mode: str):
    """Return (close frame after ffill + [start_date:] slice + column selection, diagnostics)."""
    if mode not in MODES:
        raise CliError("invalid_request", "mode must be one of " + ",".join(MODES))
    known = set(prices.stock_ids)
    missing = sum(1 for s in selected_stocks if s not in known)
    if missing:
        raise CliError("unknown_selected_stock",
                       f"{missing} selected stock(s) absent from the snapshot")

    keep = prices.dates >= np.datetime64(start_date, "ns")
    csum = np.concatenate(([0], np.cumsum(keep, dtype=np.int64)))
    series = {}
    for sid, s, e in zip(prices.stock_ids, prices.starts, prices.ends):
        k = int(csum[e] - csum[s])  # rows >= start are a prefix of a descending block
        idx = pd.DatetimeIndex(prices.dates[s:s + k], name="date")
        series[sid] = pd.Series(prices.close[s:s + k], index=idx, dtype=np.float64)
    filtered = int(csum[-1])
    if filtered == 0:
        raise CliError("empty_filtered_frame", "no snapshot rows with date >= start_date")

    diag = {
        "mode": mode,
        "mode_note": MODE_NOTES[mode],
        "pre_construction": {
            "filtered_rows": filtered,
            "series": len(series),
            "empty_series": sum(1 for v in series.values() if v.empty),
            "selected_without_rows": [s for s in selected_stocks if series[s].empty],
            "filtered_close": value_counts(prices.close[keep]),
        },
    }
    frame = pd.DataFrame(data=series).rename_axis(index="date", columns="stock_id")
    del series
    diag["constructed"] = frame_summary(frame)
    if mode == "ascending":
        frame = frame.sort_index(ascending=True)
        diag["sorted"] = frame_summary(frame)
    frame = frame.ffill()
    diag["ffilled"] = frame_summary(frame)
    try:
        frame = frame[start_date:]
    except (KeyError, ValueError, TypeError) as exc:
        raise CliError("slice_failed",
                       f"[start_date:] slice failed on {diag['ffilled']['index_direction']} "
                       f"index ({type(exc).__name__})", 1) from None
    diag["sliced"] = frame_summary(frame)
    frame = frame[list(selected_stocks)]
    diag["selected"] = frame_summary(frame)
    return frame, diag


def _feature_spec(name: str):
    if name not in FEATURES:
        raise ValueError(f"unknown feature {name}")
    kind = name.rstrip("0123456789")
    return kind, int(name[len(kind):] or 5)  # bare "rsv" means n=5


def compute_feature(close: pd.DataFrame, name: str) -> pd.DataFrame:
    kind, n = _feature_spec(name)
    if kind == "acc":
        return close.shift(n) / (close.shift(2 * n) + close) * 2
    if kind == "bias":
        return close / close.rolling(n, min_periods=1).mean()
    return ((close - close.rolling(n, min_periods=1).min())
            / (close.rolling(n, min_periods=1).max() - close.rolling(n, min_periods=1).min()))


def sample_features(close_frame: pd.DataFrame, sample_dates):
    """Return (matrix[(dates*stocks), 18], row_keys, per-feature counts).

    Each feature is computed on the frame's actual row order and sampled with
    reindex(DatetimeIndex(sample_dates), method='ffill'); no re-sorting.
    """
    target = pd.DatetimeIndex(sample_dates)
    n_dates, n_stocks = len(target), close_frame.shape[1]
    out = np.empty((n_dates, n_stocks, len(FEATURES)), dtype=np.float64)
    stats = {}
    for j, name in enumerate(FEATURES):
        feature = compute_feature(close_frame, name)
        try:
            sampled = feature.reindex(target, method="ffill")
        except ValueError as exc:
            raise CliError("reindex_failed",
                           f"reindex(method='ffill') failed on "
                           f"{index_direction(close_frame.index)} index ({type(exc).__name__})",
                           1) from None
        out[:, :, j] = sampled.to_numpy(dtype=np.float64)
        del feature, sampled
        stats[name] = value_counts(out[:, :, j])
    keys = [[d, str(s)] for d in sample_dates for s in close_frame.columns]
    return out.reshape(n_dates * n_stocks, len(FEATURES)), keys, stats


# ----------------------------------------------------------------- outputs
def render_outputs(request, input_hashes, snapshot_stats, close_diag, matrix, keys, fstats):
    files = {
        "features.f64.bin": np.ascontiguousarray(matrix, dtype="<f8").tobytes(order="C"),
        "row_keys.json": dump_json(keys, compact=True),
        "feature_names.json": dump_json(list(FEATURES)),
    }
    report = {
        "schema": REPORT_SCHEMA,
        "status": STATUS,
        "runtime": {"python": sys.version.split()[0], "numpy": np.__version__,
                    "pandas": pd.__version__},
        "request": request,
        "inputs": input_hashes,
        "matrix": {
            "file": "features.f64.bin", "dtype": "float64", "byteorder": "little",
            "order": "C", "shape": [int(matrix.shape[0]), int(matrix.shape[1])],
            "row_order": "sample_dates ascending (outer) x selected_stocks request order (inner)",
            "row_keys_file": "row_keys.json", "column_names_file": "feature_names.json",
        },
        "feature_names": list(FEATURES),
        "snapshot": snapshot_stats,
        "close_frame": close_diag,
        "sampling": {
            "method": "feature.reindex(pd.DatetimeIndex(sample_dates), method='ffill') "
                      "on the computed frame's current index order",
            "index_direction": close_diag["selected"]["index_direction"],
        },
        "features": fstats,
        "outputs": {name: sha256_hex(data) for name, data in files.items()},
        "claims": {"point_in_time_verified": False, "cache_provenance_verified": False},
        "limitations": ["candidate_legacy uses the recorded pandas version; descending "
                        "string slicing differs from pandas 0.24.2 in reviewed cases",
                        "snapshot contains current stored values, not historical versions"],
    }
    files["report.json"] = dump_json(report)
    return files


def _write_file(path: str, data: bytes) -> None:
    with open(path, "xb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def write_outputs(out_dir: str, files: dict) -> None:
    try:
        os.mkdir(out_dir)
    except FileExistsError:
        raise CliError("output_exists", "--output already exists; refusing to overwrite") from None
    except OSError as exc:
        raise CliError("output_create_failed",
                       f"cannot create --output ({type(exc).__name__})", 1) from None
    try:
        for name, data in files.items():
            _write_file(os.path.join(out_dir, name), data)
    except BaseException as exc:
        shutil.rmtree(out_dir, ignore_errors=True)  # only the directory created above
        if isinstance(exc, Exception):
            raise CliError("write_failed",
                           f"writing outputs failed ({type(exc).__name__}); new output removed",
                           1) from None
        raise


# ----------------------------------------------------------------- CLI
class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError("invalid_arguments", "invalid command-line arguments")


def _parse_args(argv):
    p = _Parser(description="Rebuild 18 candidate price features (PIT unverified).")
    p.add_argument("--prices", required=True)
    p.add_argument("--prices-sha256", required=True)
    p.add_argument("--request", required=True)
    p.add_argument("--request-sha256", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--require-pit", action="store_true")
    return p.parse_args(argv)


def _open_regular(path: str, flag: str):
    try:
        st = os.lstat(path)
    except OSError:
        raise CliError("invalid_input", f"{flag}: cannot stat input") from None
    if stat.S_ISLNK(st.st_mode):
        raise CliError("invalid_input", f"{flag} must not be a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise CliError("invalid_input", f"{flag} must be a regular file")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise CliError("invalid_input", f"{flag}: cannot open input") from None
    fst = os.fstat(fd)
    if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
        os.close(fd)
        raise CliError("invalid_input", f"{flag} changed while opening")
    return os.fdopen(fd, "rb")


def _run(args) -> dict:
    if args.require_pit:  # checked before any file is touched
        raise CliError("pit_unverified", "--require-pit cannot be satisfied: this tool never "
                                         "verifies point-in-time or cache provenance")
    for flag, value in (("--prices-sha256", args.prices_sha256),
                        ("--request-sha256", args.request_sha256)):
        if not HEX_RE.fullmatch(value):
            raise CliError("invalid_arguments", f"{flag} must be 64 hex characters")
    out = args.output
    if not out or os.path.lexists(out):
        raise CliError("output_exists", "--output must be a new, non-existing path")
    if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
        raise CliError("invalid_output", "parent of --output is not an existing directory")

    with _open_regular(args.request, "--request") as rf, \
            _open_regular(args.prices, "--prices") as pf:
        request_raw = rf.read()
        request_hash = sha256_hex(request_raw)
        if request_hash != args.request_sha256.lower():
            raise CliError("hash_mismatch", "--request sha256 mismatch")
        prices_hash, scan = hash_and_scan(pf)
        if prices_hash != args.prices_sha256.lower():
            raise CliError("hash_mismatch", "--prices sha256 mismatch")
        request = parse_request(request_raw)  # parse only after both hashes match
        prices = parse_prices(pf, scan)

    frame, diag = build_close_frame(prices, request["start_date"],
                                    request["selected_stocks"], request["mode"])
    matrix, keys, fstats = sample_features(frame, request["sample_dates"])
    files = render_outputs(request, {"prices_sha256": prices_hash, "request_sha256": request_hash},
                           prices.stats, diag, matrix, keys, fstats)
    write_outputs(out, files)
    return {
        "status": STATUS,
        "mode": request["mode"],
        "shape": [int(matrix.shape[0]), int(matrix.shape[1])],
        "outputs": {name: sha256_hex(data) for name, data in files.items()},
    }


def main(argv=None) -> int:
    try:
        summary = _run(_parse_args(argv))
    except CliError as exc:
        sys.stderr.write(json.dumps({"error": exc.code, "detail": exc.detail}, sort_keys=True) + "\n")
        return exc.exit_code
    except Exception as exc:  # unexpected: never echo content
        sys.stderr.write(json.dumps({"error": "internal_error", "detail": type(exc).__name__},
                                    sort_keys=True) + "\n")
        return 1
    sys.stdout.write(json.dumps(summary, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
