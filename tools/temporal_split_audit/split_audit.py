#!/usr/bin/env python3
"""Offline, stdlib-only temporal split auditor (narrow caller-asserted profile).

One explicit train/validation/test assignment is audited against fixed
timestamp rules. No network, DB, env, clock, random, training or other
project modules. See README.md for the exact contract.
"""

import hashlib
import json
import os
import re
import stat
import sys

SCHEMA_INPUT = "temporal-split-input/1"
SCHEMA_REPORT = "temporal-split-report/1"
SCHEMA_ERR = "temporal-split-error/1"
TIME_BASIS = "caller-asserted"

MAX_BODY_BYTES = 8388608
MAX_RECORDS = 10000

ROLES = ("train", "validation", "test")
PAIRS = (("train", "validation"), ("train", "test"), ("validation", "test"))

# Fixed code -> stage mapping. Only these pairs may ever be reported.
CODE_STAGE = {
    "invalid_raw": "arguments",
    "invalid_hash": "arguments",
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
    "top_not_object": "schema",
    "keys_mismatch": "schema",
    "schema_mismatch": "schema",
    "time_basis_invalid": "schema",
    "type_invalid": "schema",
    "id_invalid": "schema",
    "timestamp_invalid": "schema",
    "records_count_invalid": "schema",
    "duplicate_sample_id": "schema",
    "duplicate_asset_decision": "schema",
    "role_empty": "schema",
    "role_duplicate_id": "schema",
    "role_overlap": "schema",
    "unknown_sample_id": "schema",
    "coverage_mismatch": "schema",
    "unknown_failure_label": "internal",
    "unexpected_error": "internal",
    "output_failed": "output",
    "keyboard_interrupt": "interrupt",
}

_INTERNAL_PAIR = ("internal", "unknown_failure_label")

# stage -> exit code. Anything not listed here is 4 (never trusted from exc).
_EXIT_BY_STAGE = {
    "arguments": 2,
    "source_file": 2,
    "body": 2,
    "decode": 2,
    "json": 2,
    "schema": 2,
}


class SplitFailure(Exception):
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


# ---------------------------------------------------------------- helpers

_HEX = frozenset("0123456789abcdef")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_TS_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{6})Z",
    re.ASCII,
)

_TOP_KEYS = frozenset((
    "schema", "time_basis", "training_cutoff", "selection_cutoff",
    "records", "partitions",
))
_ID_FIELDS = ("sample_id", "asset_id")
_TIME_FIELDS = (
    "decision_at", "features_available_at", "label_start_at",
    "label_end_at", "label_available_at",
)
_REC_KEYS = frozenset(_ID_FIELDS + _TIME_FIELDS)


def _is_leap(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days_in_month(year, month):
    if month == 2:
        return 29 if _is_leap(year) else 28
    return 30 if month in (4, 6, 9, 11) else 31


def _valid_timestamp_text(text):
    match = _TS_RE.fullmatch(text)
    if match is None:
        return False
    year = int(match.group(1))
    month = int(match.group(2))
    day = int(match.group(3))
    hour = int(match.group(4))
    minute = int(match.group(5))
    second = int(match.group(6))
    if year < 1 or month < 1 or month > 12:
        return False
    if day < 1 or day > _days_in_month(year, month):
        return False
    return hour <= 23 and minute <= 59 and second <= 59


def _check_id(value):
    if type(value) is not str:
        raise SplitFailure("schema", "type_invalid")
    if _ID_RE.fullmatch(value) is None:
        raise SplitFailure("schema", "id_invalid")
    return value


def _check_time(value):
    if value is None:
        return None
    if type(value) is not str:
        raise SplitFailure("schema", "type_invalid")
    if not _valid_timestamp_text(value):
        raise SplitFailure("schema", "timestamp_invalid")
    return value


def _validate_hash(expected_sha256):
    if (
        type(expected_sha256) is not str
        or len(expected_sha256) != 64
        or not frozenset(expected_sha256) <= _HEX
    ):
        raise SplitFailure("arguments", "invalid_hash")


def _validate_path(path):
    if type(path) is not str or path == "" or "\0" in path:
        raise SplitFailure("arguments", "invalid_path")
    try:
        return os.fsencode(path)
    except (UnicodeError, ValueError):
        raise SplitFailure("arguments", "invalid_path") from None


# ------------------------------------------------------- document schema

def _validate_document(document):
    """Validate the whole input first; return fresh normalized structures."""
    if type(document) is not dict:
        raise SplitFailure("schema", "top_not_object")
    if frozenset(document.keys()) != _TOP_KEYS:
        raise SplitFailure("schema", "keys_mismatch")

    schema = document["schema"]
    if type(schema) is not str or schema != SCHEMA_INPUT:
        raise SplitFailure("schema", "schema_mismatch")
    basis = document["time_basis"]
    if type(basis) is not str or basis != TIME_BASIS:
        raise SplitFailure("schema", "time_basis_invalid")

    training = _check_time(document["training_cutoff"])
    selection = _check_time(document["selection_cutoff"])

    raw_records = document["records"]
    if type(raw_records) is not list:
        raise SplitFailure("schema", "type_invalid")
    if not 1 <= len(raw_records) <= MAX_RECORDS:
        raise SplitFailure("schema", "records_count_invalid")

    records = {}
    asset_decisions = set()
    for raw in raw_records:
        if type(raw) is not dict:
            raise SplitFailure("schema", "type_invalid")
        if frozenset(raw.keys()) != _REC_KEYS:
            raise SplitFailure("schema", "keys_mismatch")
        rec = {}
        for name in _ID_FIELDS:
            rec[name] = _check_id(raw[name])
        for name in _TIME_FIELDS:
            rec[name] = _check_time(raw[name])
        if rec["sample_id"] in records:
            raise SplitFailure("schema", "duplicate_sample_id")
        if rec["decision_at"] is not None:
            key = (rec["asset_id"], rec["decision_at"])
            if key in asset_decisions:
                raise SplitFailure("schema", "duplicate_asset_decision")
            asset_decisions.add(key)
        records[rec["sample_id"]] = rec

    parts = document["partitions"]
    if type(parts) is not dict:
        raise SplitFailure("schema", "type_invalid")
    if frozenset(parts.keys()) != frozenset(ROLES):
        raise SplitFailure("schema", "keys_mismatch")

    role_of = {}
    counts = {}
    for role in ROLES:
        ids = parts[role]
        if type(ids) is not list:
            raise SplitFailure("schema", "type_invalid")
        if len(ids) == 0:
            raise SplitFailure("schema", "role_empty")
        if len(ids) > len(records):
            raise SplitFailure("schema", "coverage_mismatch")
        seen = set()
        for value in ids:
            _check_id(value)
            if value in seen:
                raise SplitFailure("schema", "role_duplicate_id")
            seen.add(value)
            if value not in records:
                raise SplitFailure("schema", "unknown_sample_id")
            if value in role_of:
                raise SplitFailure("schema", "role_overlap")
            role_of[value] = role
        counts[role] = len(ids)
    if len(role_of) != len(records):
        raise SplitFailure("schema", "coverage_mismatch")
    return training, selection, records, role_of, counts


# ---------------------------------------------------------------- audit

def _record_codes(rec, role, training, selection):
    codes = set()
    decision = rec["decision_at"]
    features = rec["features_available_at"]
    start = rec["label_start_at"]
    end = rec["label_end_at"]
    available = rec["label_available_at"]

    for name in _TIME_FIELDS:
        if rec[name] is None:
            codes.add("missing_" + name)

    if features is not None and decision is not None:
        if not features < decision:
            codes.add("feature_not_before_decision")
    if decision is not None and start is not None:
        if not decision < start:
            codes.add("label_not_after_decision")
    if start is not None and end is not None:
        if not start < end:
            codes.add("label_interval_nonpositive")
    if available is not None and end is not None:
        if not available >= end:
            codes.add("label_available_before_end")

    if role == "train":
        if training is not None:
            if decision is not None and decision >= training:
                codes.add("train_decision_not_before_fit")
            if available is not None and available >= training:
                codes.add("train_label_not_available_before_fit")
    elif role == "validation":
        if training is not None:
            if decision is not None and decision <= training:
                codes.add("validation_decision_not_after_fit")
        if selection is not None:
            if decision is not None and decision >= selection:
                codes.add("validation_decision_not_before_selection")
            if available is not None and available >= selection:
                codes.add("validation_label_not_available_before_selection")
    else:
        if selection is not None:
            if decision is not None and decision <= selection:
                codes.add("test_decision_not_after_selection")
    return codes


def _first_intersection(role_a, role_b, list_a, list_b):
    """Two-pointer search over (start, end, sample_id) sorted lists.

    Closed intervals; touching endpoints intersect. Returns a witness dict
    or None. Deterministic for a given set of intervals.
    """
    i = 0
    j = 0
    while i < len(list_a) and j < len(list_b):
        a = list_a[i]
        b = list_b[j]
        if a[1] < b[0]:
            i += 1
        elif b[1] < a[0]:
            j += 1
        else:
            return {
                "roles": [role_a, role_b],
                "sample_ids": [a[2], b[2]],
                "intersection_start": max(a[0], b[0]),
                "intersection_end": min(a[1], b[1]),
            }
    return None


def _build_report(document, input_sha256):
    training, selection, records, role_of, counts = _validate_document(
        document)

    global_codes = set()
    if training is None:
        global_codes.add("missing_training_cutoff")
    if selection is None:
        global_codes.add("missing_selection_cutoff")
    if training is not None and selection is not None:
        if training >= selection:
            global_codes.add("cutoff_order_invalid")

    findings = []
    intervals = {role: [] for role in ROLES}
    for sample_id in sorted(records):
        rec = records[sample_id]
        role = role_of[sample_id]
        codes = _record_codes(rec, role, training, selection)
        if codes:
            findings.append({
                "sample_id": sample_id,
                "asset_id": rec["asset_id"],
                "role": role,
                "codes": sorted(codes),
            })
        start = rec["label_start_at"]
        end = rec["label_end_at"]
        if start is not None and end is not None and start < end:
            intervals[role].append((start, end, sample_id))
    for role in ROLES:
        intervals[role].sort()

    witnesses = []
    for role_a, role_b in PAIRS:
        witness = _first_intersection(
            role_a, role_b, intervals[role_a], intervals[role_b])
        if witness is not None:
            witnesses.append(witness)

    consistent = not global_codes and not findings and not witnesses
    return {
        "schema": SCHEMA_REPORT,
        "status": "consistent" if consistent else "blocked",
        "time_basis": TIME_BASIS,
        "input_sha256": input_sha256,
        "records_count": len(records),
        "partition_counts": {
            "train": counts["train"],
            "validation": counts["validation"],
            "test": counts["test"],
        },
        "cutoffs": {
            "training_cutoff": training,
            "selection_cutoff": selection,
        },
        "global_codes": sorted(global_codes),
        "record_findings": findings,
        "overlap_witnesses": witnesses,
        "claims": {
            "evidence_independently_verified": False,
            "pit_verified": False,
            "holdout_unseen_verified": False,
            "training_executed": False,
            "execution_authorized": False,
        },
    }


# ------------------------------------------------------------ JSON layer

def _reject_number(_token):
    raise SplitFailure("json", "numeric_token")


def _reject_constant(_token):
    raise SplitFailure("json", "nonfinite_constant")


def _check_text(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise SplitFailure("json", "invalid_unicode") from None


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SplitFailure("json", "duplicate_key")
        result[key] = value
    return result


def _check_strings(data):
    """Iteratively reject unpaired surrogates in any key or string."""
    stack = [data]
    while stack:
        item = stack.pop()
        kind = type(item)
        if kind is str:
            _check_text(item)
        elif kind is list:
            stack.extend(item)
        elif kind is dict:
            for key, value in item.items():
                _check_text(key)
                stack.append(value)


def _load_json(text):
    try:
        data = json.loads(
            text,
            parse_int=_reject_number,
            parse_float=_reject_number,
            parse_constant=_reject_constant,
            object_pairs_hook=_object_pairs,
        )
    except SplitFailure:
        raise
    except RecursionError:
        raise SplitFailure("json", "nesting_too_deep") from None
    except ValueError:
        raise SplitFailure("json", "json_invalid") from None
    _check_strings(data)
    return data


# ------------------------------------------------------------ public API

def audit_document(document):
    """Pure audit of an already-parsed document; input_sha256 is None."""
    return _build_report(document, None)


def parse_response(raw, expected_sha256):
    if type(raw) is not bytes:
        raise SplitFailure("arguments", "invalid_raw")
    _validate_hash(expected_sha256)
    if len(raw) == 0:
        raise SplitFailure("body", "empty_body")
    if len(raw) > MAX_BODY_BYTES:
        raise SplitFailure("body", "body_too_large")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise SplitFailure("body", "hash_mismatch")

    if raw.startswith(b"\xef\xbb\xbf"):
        raise SplitFailure("decode", "bom_present")
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise SplitFailure("decode", "invalid_utf8") from None

    document = _load_json(text)
    return _build_report(document, digest)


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
        raise SplitFailure("body", "body_too_large")
    return b"".join(chunks)


def inspect_file(path, expected_sha256):
    path_bytes = _validate_path(path)
    _validate_hash(expected_sha256)

    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise SplitFailure("source_file", "open_failed")
    flags = (os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(path_bytes, flags)
    except OSError:
        raise SplitFailure("source_file", "open_failed") from None
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            raise SplitFailure("source_file", "read_failed") from None
        if not stat.S_ISREG(st.st_mode):
            raise SplitFailure("source_file", "not_regular_file")
        if st.st_size > MAX_BODY_BYTES:
            raise SplitFailure("body", "body_too_large")
        try:
            raw = _read_bounded(fd)
        except OSError:
            raise SplitFailure("source_file", "read_failed") from None
    finally:
        os.close(fd)
    return parse_response(raw, expected_sha256)


# -------------------------------------------------------------------- CLI

_HELP = (
    "usage: split_audit.py inspect --input PATH --expected-sha256 HEX\n"
    "Offline temporal split auditor (caller-asserted times). Each option "
    "is required exactly once; no abbreviations or '=' forms.\n"
    "Exit codes: 0 consistent report, 3 blocked report, "
    "2 argument/source validation failure, 4 unexpected or output failure, "
    "130 interrupt.\n"
)

_OPTIONS = ("--input", "--expected-sha256")


def _dump(obj):
    return json.dumps(obj, ensure_ascii=True, allow_nan=False,
                      sort_keys=True, separators=(",", ":")) + "\n"


def _error_line(command, stage, code):
    return _dump({"schema": SCHEMA_ERR, "command": command,
                  "status": "error", "stage": stage, "code": code})


def _classify(exc):
    """Return (stage, code, exit_code) from a failure, re-validated."""
    stage = getattr(exc, "stage", None)
    code = getattr(exc, "code", None)
    if (type(stage) is not str or type(code) is not str
            or CODE_STAGE.get(code) != stage
            or stage == "interrupt"):
        stage, code = _INTERNAL_PAIR
    return stage, code, _EXIT_BY_STAGE.get(stage, 4)


def _emit_error(command, stage, code):
    try:
        sys.stderr.write(_error_line(command, stage, code))
        sys.stderr.flush()
    except Exception:
        pass


def _parse_cli(argv):
    """Return ('help', None) or ('inspect', options dict); raises failure."""
    bad = SplitFailure("arguments", "invalid_arguments")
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
    if len(rest) != 4:
        raise bad
    options = {}
    for pos in range(0, 4, 2):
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
        except SplitFailure as exc:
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
                options["--input"], options["--expected-sha256"])
        except SplitFailure as exc:
            stage, code, exit_code = _classify(exc)
            _emit_error(command, stage, code)
            return exit_code

        status = result.get("status") if type(result) is dict else None
        if status == "consistent":
            exit_code = 0
        elif status == "blocked":
            exit_code = 3
        else:
            _emit_error(command, "internal", "unexpected_error")
            return 4

        try:
            line = _dump(result)
            sys.stdout.write(line)
            sys.stdout.flush()
        except Exception:
            # stdout may already hold partial bytes of the line.
            _emit_error(command, "output", "output_failed")
            return 4
        return exit_code
    except KeyboardInterrupt:
        _emit_error(command, "interrupt", "keyboard_interrupt")
        return 130
    except Exception:
        _emit_error(command, "internal", "unexpected_error")
        return 4


if __name__ == "__main__":
    sys.exit(main())
