#!/usr/bin/env python3
"""Offline, stdlib-only parser for saved TWSE/TPEX valuation JSON bodies.

Narrow engineering profile (proposal). No network, DB, env, clock, random,
or other project modules. See README.md for the exact contract.
"""

import hashlib
import json
import os
import re
import stat
import sys

SCHEMA_OK = "valuation-observation-inspect/1"
SCHEMA_ERR = "valuation-observation-error/1"

MAX_BODY_BYTES = 8388608
MAX_ROWS = 20000
MAX_CELL_BYTES = 16384
MAX_TOTAL_DIGITS = 64
MAX_FRACTION_DIGITS = 32

_DIGITS = frozenset("0123456789")
_HEX = frozenset("0123456789abcdef")
_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")

# Fixed code -> stage mapping. Only these pairs may ever be reported.
CODE_STAGE = {
    "invalid_raw": "arguments",
    "invalid_hash": "arguments",
    "invalid_market": "arguments",
    "invalid_expected_date": "arguments",
    "invalid_path": "arguments",
    "invalid_arguments": "arguments",
    "open_failed": "source_file",
    "not_regular_file": "source_file",
    "read_failed": "source_file",
    "empty_body": "body",
    "body_too_large": "body",
    "hash_mismatch": "body",
    "bom_present": "decode",
    "invalid_utf8": "decode",
    "json_invalid": "json",
    "duplicate_key": "json",
    "numeric_token": "json",
    "nonfinite_constant": "json",
    "nesting_too_deep": "json",
    "invalid_unicode": "json",
    "top_not_array": "schema",
    "empty_array": "schema",
    "too_many_rows": "schema",
    "row_not_object": "schema",
    "keys_mismatch": "schema",
    "value_not_string": "schema",
    "string_too_long": "schema",
    "code_invalid": "fields",
    "code_duplicate": "fields",
    "date_invalid": "fields",
    "date_mismatch": "fields",
    "opaque_empty": "fields",
    "measurement_invalid": "fields",
    "unknown_failure_label": "internal",
    "unexpected_error": "internal",
    "output_failed": "output",
    "keyboard_interrupt": "interrupt",
}

_INTERNAL_PAIR = ("internal", "unknown_failure_label")


class ParserFailure(Exception):
    """Known failure carrying only fixed stage/code labels."""

    def __init__(self, stage, code):
        if (
            type(stage) is not str
            or type(code) is not str
            or CODE_STAGE.get(code) != stage
        ):
            stage, code = _INTERNAL_PAIR
        super().__init__(stage, code)
        self._stage = stage
        self._code = code

    @property
    def stage(self):
        return self._stage

    @property
    def code(self):
        return self._code

    def __str__(self):
        return "%s:%s" % (self._stage, self._code)


PROFILES = {
    "twse": {
        "profile": "twse-valuation-json-observed/1",
        "keys": ("Date", "Code", "Name", "ClosePrice", "DividendYield",
                 "DividendYear", "PEratio", "PBratio", "FiscalYearQuarter"),
        "code_field": "Code",
        "date_field": "Date",
        "opaque": ("Name", "DividendYear", "FiscalYearQuarter"),
        "measurements": ("ClosePrice", "DividendYield", "PEratio", "PBratio"),
        "missing": {"ClosePrice": "", "DividendYield": "", "PEratio": ""},
    },
    "tpex": {
        "profile": "tpex-valuation-json-observed/1",
        "keys": ("Date", "SecuritiesCompanyCode", "CompanyName",
                 "PriceEarningRatio", "DividendPerShare", "YieldRatio",
                 "PriceBookRatio"),
        "code_field": "SecuritiesCompanyCode",
        "date_field": "Date",
        "opaque": ("CompanyName",),
        "measurements": ("PriceEarningRatio", "DividendPerShare",
                         "YieldRatio", "PriceBookRatio"),
        "missing": {"PriceEarningRatio": "N/A"},
    },
}

BLOCKERS = (
    "issuer_id_unresolved",
    "publication_time_unknown",
    "first_seen_unverified",
    "revision_seq_not_provided_by_source",
    "currency_unconfirmed",
    "source_date_semantics_not_verified",
    "measurement_semantics_not_fully_verified",
)


# ---------------------------------------------------------------- helpers

def _all_in(text, allowed):
    for ch in text:
        if ch not in allowed:
            return False
    return True


def _is_leap(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days_in_month(year, month):
    if month == 2:
        return 29 if _is_leap(year) else 28
    return 30 if month in (4, 6, 9, 11) else 31


def _iso(year, month, day):
    """Return ISO string for a real calendar date in 0001..9999, else None."""
    if not (1 <= year <= 9999 and 1 <= month <= 12):
        return None
    if not (1 <= day <= _days_in_month(year, month)):
        return None
    return "%04d-%02d-%02d" % (year, month, day)


def _valid_expected_date(text):
    if type(text) is not str or len(text) != 10:
        return False
    if text[4] != "-" or text[7] != "-":
        return False
    parts = (text[0:4], text[5:7], text[8:10])
    for part in parts:
        if not _all_in(part, _DIGITS):
            return False
    return _iso(int(parts[0]), int(parts[1]), int(parts[2])) == text


def _source_date_to_iso(market, text):
    """Convert a raw source date to ISO; None if malformed/not a real date."""
    if not _all_in(text, _DIGITS):
        return None
    if market == "twse":
        if len(text) != 8:
            return None
        return _iso(int(text[0:4]), int(text[4:6]), int(text[6:8]))
    if len(text) != 7:
        return None
    roc = int(text[0:3])
    if not 1 <= roc <= 999:
        return None
    return _iso(roc + 1911, int(text[3:5]), int(text[5:7]))


def _validate_common_args(expected_sha256, market, expected_date_iso):
    if (
        type(expected_sha256) is not str
        or len(expected_sha256) != 64
        or not _all_in(expected_sha256, _HEX)
    ):
        raise ParserFailure("arguments", "invalid_hash")
    if type(market) is not str or market not in PROFILES:
        raise ParserFailure("arguments", "invalid_market")
    if not _valid_expected_date(expected_date_iso):
        raise ParserFailure("arguments", "invalid_expected_date")


def _validate_path(path):
    if type(path) is not str or path == "" or "\0" in path:
        raise ParserFailure("arguments", "invalid_path")
    try:
        return os.fsencode(path)
    except (UnicodeError, ValueError):
        raise ParserFailure("arguments", "invalid_path") from None


# ------------------------------------------------------------ JSON layer

def _reject_number(_token):
    raise ParserFailure("json", "numeric_token")


def _reject_constant(_token):
    raise ParserFailure("json", "nonfinite_constant")


def _check_text(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ParserFailure("json", "invalid_unicode") from None


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        _check_text(key)
        if type(value) is str:
            _check_text(value)
        if key in result:
            raise ParserFailure("json", "duplicate_key")
        result[key] = value
    return result


def _load_json(text):
    try:
        return json.loads(
            text,
            parse_int=_reject_number,
            parse_float=_reject_number,
            parse_constant=_reject_constant,
            object_pairs_hook=_object_pairs,
        )
    except ParserFailure:
        raise
    except RecursionError:
        raise ParserFailure("json", "nesting_too_deep") from None
    except ValueError:
        raise ParserFailure("json", "json_invalid") from None


# ---------------------------------------------------------- schema layer

def _check_schema(data, profile):
    if type(data) is not list:
        raise ParserFailure("schema", "top_not_array")
    if not data:
        raise ParserFailure("schema", "empty_array")
    if len(data) > MAX_ROWS:
        raise ParserFailure("schema", "too_many_rows")
    keyset = frozenset(profile["keys"])
    for row in data:
        if type(row) is not dict:
            raise ParserFailure("schema", "row_not_object")
        if frozenset(row.keys()) != keyset:
            raise ParserFailure("schema", "keys_mismatch")
        for value in row.values():
            if type(value) is not str:
                raise ParserFailure("schema", "value_not_string")
            _check_text(value)
            if len(value) > MAX_CELL_BYTES:
                raise ParserFailure("schema", "string_too_long")
            if len(value.encode("utf-8")) > MAX_CELL_BYTES:
                raise ParserFailure("schema", "string_too_long")


def _classify_number(text):
    """Return (is_zero, is_negative) for a valid number, else None."""
    if _NUMBER_RE.fullmatch(text) is None:
        return None
    negative = text.startswith("-")
    body = text[1:] if negative else text
    if "." in body:
        int_part, frac_part = body.split(".")
    else:
        int_part, frac_part = body, ""
    if len(frac_part) > MAX_FRACTION_DIGITS:
        return None
    if len(int_part) + len(frac_part) > MAX_TOTAL_DIGITS:
        return None
    is_zero = _all_in(int_part + frac_part, frozenset("0"))
    if negative and is_zero:
        return None
    return (is_zero, negative and not is_zero)


def _build(data, raw_len, sha, market, expected_date):
    profile = PROFILES[market]
    code_field = profile["code_field"]
    date_field = profile["date_field"]
    missing_map = profile["missing"]
    meas_fields = profile["measurements"]

    summary_meas = {}
    for field in meas_fields:
        summary_meas[field] = {"numeric": 0, "source_missing": 0,
                               "zero": 0, "negative": 0}
    seen = set()
    date_counts = {}
    observations = []

    for index, row in enumerate(data):
        code = row[code_field]
        if len(code) != 4 or not _all_in(code, _DIGITS):
            raise ParserFailure("fields", "code_invalid")
        if code in seen:
            raise ParserFailure("fields", "code_duplicate")
        seen.add(code)

        date_raw = row[date_field]
        date_iso = _source_date_to_iso(market, date_raw)
        if date_iso is None:
            raise ParserFailure("fields", "date_invalid")
        if date_iso != expected_date:
            raise ParserFailure("fields", "date_mismatch")
        date_counts[date_iso] = date_counts.get(date_iso, 0) + 1

        for field in profile["opaque"]:
            if row[field] == "":
                raise ParserFailure("fields", "opaque_empty")

        measurements = {}
        for field in meas_fields:
            raw_value = row[field]
            counts = summary_meas[field]
            if field in missing_map and raw_value == missing_map[field]:
                measurements[field] = {
                    "source_field": field, "raw": raw_value,
                    "value": None, "status": "source_missing"}
                counts["source_missing"] += 1
                continue
            info = _classify_number(raw_value)
            if info is None:
                raise ParserFailure("fields", "measurement_invalid")
            measurements[field] = {
                "source_field": field, "raw": raw_value,
                "value": raw_value, "status": "numeric"}
            counts["numeric"] += 1
            if info[0]:
                counts["zero"] += 1
            if info[1]:
                counts["negative"] += 1

        observations.append({
            "market": market,
            "source_file_sha256": sha,
            "row_index": index,
            "company_code_raw": code,
            "source_date_raw": date_raw,
            "source_date_iso": date_iso,
            "measurements": measurements,
            "raw": dict(row),
            "issuer_id": None,
            "published_at": None,
            "first_seen_at": None,
            "revision_seq": None,
            "currency": None,
            "readiness": False,
            "publication_verified": False,
            "first_seen_verified": False,
            "revision_history_complete": False,
            "blockers": list(BLOCKERS),
        })

    return {
        "schema": SCHEMA_OK,
        "command": "inspect",
        "status": "parsed",
        "profile": profile["profile"],
        "proposed": True,
        "market": market,
        "expected_date": expected_date,
        "input_sha256": sha,
        "body_bytes": raw_len,
        "summary": {
            "rows": len(data),
            "source_date_counts": date_counts,
            "measurements": summary_meas,
        },
        "observations": observations,
        "claims": {
            "source_authenticity_verified": False,
            "historical_availability_verified": False,
            "evidence_independently_verified": False,
            "database_applied": False,
        },
    }


# ------------------------------------------------------------- public API

def parse_response(raw, expected_sha256, market, expected_date_iso):
    if type(raw) is not bytes:
        raise ParserFailure("arguments", "invalid_raw")
    _validate_common_args(expected_sha256, market, expected_date_iso)

    if len(raw) == 0:
        raise ParserFailure("body", "empty_body")
    if len(raw) > MAX_BODY_BYTES:
        raise ParserFailure("body", "body_too_large")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise ParserFailure("body", "hash_mismatch")

    if raw.startswith(b"\xef\xbb\xbf"):
        raise ParserFailure("decode", "bom_present")
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise ParserFailure("decode", "invalid_utf8") from None

    data = _load_json(text)
    _check_schema(data, PROFILES[market])
    return _build(data, len(raw), digest, market, expected_date_iso)


def _read_bounded(fd):
    chunks = []
    total = 0
    limit = MAX_BODY_BYTES + 1
    while total < limit:
        chunk = os.read(fd, min(65536, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > MAX_BODY_BYTES:
        raise ParserFailure("body", "body_too_large")
    return b"".join(chunks)


def inspect_file(path, expected_sha256, market, expected_date_iso):
    path_bytes = _validate_path(path)
    _validate_common_args(expected_sha256, market, expected_date_iso)

    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise ParserFailure("source_file", "open_failed")
    flags = (os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(path_bytes, flags)
    except OSError:
        raise ParserFailure("source_file", "open_failed") from None
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            raise ParserFailure("source_file", "read_failed") from None
        if not stat.S_ISREG(st.st_mode):
            raise ParserFailure("source_file", "not_regular_file")
        if st.st_size > MAX_BODY_BYTES:
            raise ParserFailure("body", "body_too_large")
        try:
            raw = _read_bounded(fd)
        except OSError:
            raise ParserFailure("source_file", "read_failed") from None
    finally:
        os.close(fd)
    return parse_response(raw, expected_sha256, market, expected_date_iso)


# -------------------------------------------------------------------- CLI

_HELP = (
    "usage: valuation_json.py inspect --input PATH --expected-sha256 HEX "
    "--market twse|tpex --expected-date YYYY-MM-DD\n"
    "Offline parser for saved valuation JSON. Each option is required "
    "exactly once; no abbreviations or '=' forms.\n"
    "Exit codes: 0 ok, 2 argument/source validation failure, "
    "4 unexpected or output failure, 130 interrupt.\n"
)

_OPTIONS = ("--input", "--expected-sha256", "--market", "--expected-date")


def _error_line(command, stage, code):
    return json.dumps(
        {"schema": SCHEMA_ERR, "command": command, "status": "error",
         "stage": stage, "code": code},
        ensure_ascii=True, allow_nan=False, sort_keys=True,
        separators=(",", ":")) + "\n"


def _classify(exc):
    """Return (stage, code, exit_code) from a ParserFailure, re-validated."""
    stage = getattr(exc, "stage", None)
    code = getattr(exc, "code", None)
    if type(stage) is not str or type(code) is not str \
            or CODE_STAGE.get(code) != stage:
        stage, code = _INTERNAL_PAIR
    if stage in ("internal", "output", "interrupt"):
        return stage, code, 4
    return stage, code, 2


def _emit_error(command, stage, code):
    try:
        sys.stderr.write(_error_line(command, stage, code))
        sys.stderr.flush()
    except Exception:
        pass


def _parse_cli(argv):
    """Return ('help', None) or ('inspect', options dict); raises failure."""
    bad = ParserFailure("arguments", "invalid_arguments")
    if not isinstance(argv, (list, tuple)):
        raise bad
    for item in argv:
        if type(item) is not str:
            raise bad
    args = list(argv)
    if args == ["--help"]:
        return "help", None
    if not args or args[0] != "inspect":
        raise bad
    rest = args[1:]
    if len(rest) != 8:
        raise bad
    options = {}
    for pos in range(0, 8, 2):
        name, value = rest[pos], rest[pos + 1]
        if name not in _OPTIONS or name in options:
            raise bad
        options[name] = value
    return "inspect", options


def main(argv=None):
    command = None
    try:
        if argv is None:
            argv = sys.argv[1:]
        try:
            kind, options = _parse_cli(argv)
        except ParserFailure as exc:
            if (isinstance(argv, (list, tuple)) and argv
                    and all(type(a) is str for a in argv)
                    and argv[0] == "inspect"):
                command = "inspect"
            stage, code, exit_code = _classify(exc)
            _emit_error(command, stage, code)
            return exit_code

        if kind == "help":
            try:
                sys.stdout.write(_HELP)
                sys.stdout.flush()
            except Exception:
                _emit_error(None, "output", "output_failed")
                return 4
            return 0

        command = "inspect"
        try:
            result = inspect_file(
                options["--input"], options["--expected-sha256"],
                options["--market"], options["--expected-date"])
        except ParserFailure as exc:
            stage, code, exit_code = _classify(exc)
            _emit_error(command, stage, code)
            return exit_code

        try:
            line = json.dumps(result, ensure_ascii=True, allow_nan=False,
                              sort_keys=True, separators=(",", ":")) + "\n"
            sys.stdout.write(line)
            sys.stdout.flush()
        except Exception:
            # stdout may already hold partial bytes of the line.
            _emit_error(command, "output", "output_failed")
            return 4
        return 0
    except KeyboardInterrupt:
        _emit_error(command, "interrupt", "keyboard_interrupt")
        return 130
    except Exception:
        _emit_error(command, "internal", "unexpected_error")
        return 4


if __name__ == "__main__":
    sys.exit(main())
