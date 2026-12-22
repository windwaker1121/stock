"""Offline, stdlib-only parser/CLI for one saved monthly-revenue JSON body.

Local-phase tool: one market and one body per call, explicit expected SHA-256
and expected period, whole-input accept or whole-input reject.  It performs no
network, database, environment, clock, random or write operations and never
calls any temporal validator.  A "parsed" result is NOT temporal-ready; see the
``profile`` and ``claims`` fields and README.md.
"""

import datetime
import errno
import hashlib
import json
import os
import re
import stat
import sys

SCHEMA = "revenue-observation-inspect/1"
ERROR_SCHEMA = "revenue-observation-error/1"
PROFILE = "tw-monthly-revenue-json-observed/1"

MAX_BODY_BYTES = 8388608
MAX_ROWS = 20000
MAX_STRING_BYTES = 16384
MAX_AMOUNT_DIGITS = 64
_READ_CHUNK = 1 << 20

MARKETS = ("twse", "tpex")

F_REPORT_DATE = "出表日期"
F_PERIOD = "資料年月"
F_CODE = "公司代號"
F_REVENUE = "營業收入-當月營收"

FIELDS = (
    F_REPORT_DATE,
    F_PERIOD,
    F_CODE,
    "公司名稱",
    "產業別",
    F_REVENUE,
    "營業收入-上月營收",
    "營業收入-去年當月營收",
    "營業收入-上月比較增減(%)",
    "營業收入-去年同月增減(%)",
    "累計營業收入-當月累計營收",
    "累計營業收入-去年累計營收",
    "累計營業收入-前期比較增減(%)",
    "備註",
)
_FIELD_SET = frozenset(FIELDS)

BLOCKERS = (
    "unit_unconfirmed",
    "currency_unconfirmed",
    "accounting_basis_unconfirmed",
    "issuer_id_unresolved",
    "publication_time_unknown",
    "revision_seq_not_provided_by_source",
    "first_seen_unverified",
    "period_semantics_not_source_verified",
)

# Canonical fixed error labels: code -> stage.  One canonical code per failure.
ERRORS = {
    "invalid_argument": "argument",
    "input_unreadable": "input",
    "input_not_regular": "input",
    "input_empty": "input",
    "input_too_large": "input",
    "hash_mismatch": "hash",
    "bom_present": "encoding",
    "utf8_invalid": "encoding",
    "json_invalid": "json",
    "json_duplicate_key": "json",
    "json_nonfinite": "json",
    "json_numeric_token": "json",
    "json_too_deep": "json",
    "json_surrogate": "json",
    "top_level_not_array": "schema",
    "array_empty": "schema",
    "too_many_rows": "schema",
    "row_not_object": "schema",
    "key_mismatch": "schema",
    "cell_not_string": "schema",
    "string_too_long": "schema",
    "company_code_invalid": "identity",
    "duplicate_company_period": "identity",
    "period_invalid": "date",
    "report_date_invalid": "date",
    "period_mismatch": "date",
    "monthly_revenue_invalid": "numeric",
    "monthly_revenue_too_long": "numeric",
    "unexpected": "internal",
    "interrupted": "internal",
    "output_failed": "output",
}

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_PERIOD_ARG_RE = re.compile(r"[0-9]{4}-[0-9]{2}")
_CODE_RE = re.compile(r"[0-9]{4}")
_SRC_PERIOD_RE = re.compile(r"[0-9]{5}")
_SRC_DATE_RE = re.compile(r"[0-9]{7}")
_AMOUNT_RE = re.compile(r"(?:0|-[1-9][0-9]*|[1-9][0-9]*)")

_OPTIONS = ("--input", "--expected-sha256", "--market", "--expected-period")

HELP_TEXT = (
    "usage: revenue_json.py inspect --input PATH --expected-sha256 HEX "
    "--market twse|tpex --expected-period YYYY-MM\n"
    "       revenue_json.py --help\n"
    "\n"
    "Offline inspection of one saved monthly-revenue JSON body. "
    "All four options are required exactly once; no defaults.\n"
)


class ParserFailure(Exception):
    """Whole-input rejection carrying only fixed (stage, code) labels."""

    def __init__(self, stage, code):
        super().__init__(code)
        self.stage = stage
        self.code = code

    def __str__(self):
        return "%s:%s" % (self.stage, self.code)


def _fail(code):
    return ParserFailure(ERRORS[code], code)


# ---------------------------------------------------------------- arguments

def _validate_core_args(expected_sha256, market, expected_period):
    if type(expected_sha256) is not str or not _SHA_RE.fullmatch(expected_sha256):
        raise _fail("invalid_argument")
    if type(market) is not str or market not in MARKETS:
        raise _fail("invalid_argument")
    if type(expected_period) is not str or not _PERIOD_ARG_RE.fullmatch(expected_period):
        raise _fail("invalid_argument")
    year = int(expected_period[:4])
    month = int(expected_period[5:7])
    if not (1 <= year <= 9999 and 1 <= month <= 12):
        raise _fail("invalid_argument")


def _validate_path(path):
    if type(path) is not str or not path or "\x00" in path:
        raise _fail("invalid_argument")
    try:
        os.fsencode(path)
    except UnicodeError:
        raise _fail("invalid_argument") from None


# ------------------------------------------------------------- JSON loading

def _no_number(_token):
    raise _fail("json_numeric_token")


def _no_constant(_token):
    raise _fail("json_nonfinite")


def _object_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _fail("json_duplicate_key")
        try:
            key.encode("utf-8")
        except UnicodeEncodeError:
            raise _fail("json_surrogate") from None
        out[key] = value
    return out


def _load_json(text):
    try:
        return json.loads(
            text,
            object_pairs_hook=_object_pairs,
            parse_int=_no_number,
            parse_float=_no_number,
            parse_constant=_no_constant,
        )
    except ParserFailure:
        raise
    except RecursionError:
        raise _fail("json_too_deep") from None
    except ValueError:  # JSONDecodeError and UnicodeError are ValueErrors
        raise _fail("json_invalid") from None


# --------------------------------------------------------------- row checks

def _check_structure(data):
    if type(data) is not list:
        raise _fail("top_level_not_array")
    if not data:
        raise _fail("array_empty")
    if len(data) > MAX_ROWS:
        raise _fail("too_many_rows")
    for row in data:
        if type(row) is not dict:
            raise _fail("row_not_object")
        if len(row) != len(FIELDS) or set(row) != _FIELD_SET:
            raise _fail("key_mismatch")
        for value in row.values():
            if type(value) is not str:
                raise _fail("cell_not_string")
            if len(value) > MAX_STRING_BYTES:
                raise _fail("string_too_long")
            try:
                size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                raise _fail("json_surrogate") from None
            if size > MAX_STRING_BYTES:
                raise _fail("string_too_long")


def _parse_source_period(text):
    if not _SRC_PERIOD_RE.fullmatch(text):
        raise _fail("period_invalid")
    roc = int(text[:3])
    month = int(text[3:])
    if not (1 <= roc <= 999 and 1 <= month <= 12):
        raise _fail("period_invalid")
    return "%04d-%02d" % (roc + 1911, month)


def _parse_report_date(text):
    if not _SRC_DATE_RE.fullmatch(text):
        raise _fail("report_date_invalid")
    roc = int(text[:3])
    if not 1 <= roc <= 999:
        raise _fail("report_date_invalid")
    try:
        return datetime.date(roc + 1911, int(text[3:5]), int(text[5:])).isoformat()
    except ValueError:
        raise _fail("report_date_invalid") from None


def _check_amount(text):
    if not _AMOUNT_RE.fullmatch(text):
        raise _fail("monthly_revenue_invalid")
    digits = len(text) - 1 if text[0] == "-" else len(text)
    if digits > MAX_AMOUNT_DIGITS:
        raise _fail("monthly_revenue_too_long")
    return text  # already canonical; never converted through float


# ------------------------------------------------------------------ library

def parse_response(raw, expected_sha256, market, expected_period):
    """Parse one in-memory body (pure; no I/O).  Raises ParserFailure."""
    if type(raw) is not bytes:
        raise _fail("invalid_argument")
    _validate_core_args(expected_sha256, market, expected_period)

    if len(raw) == 0:
        raise _fail("input_empty")
    if len(raw) > MAX_BODY_BYTES:
        raise _fail("input_too_large")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise _fail("hash_mismatch")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise _fail("bom_present")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _fail("utf8_invalid") from None

    data = _load_json(text)
    _check_structure(data)

    observations = []
    seen = set()
    date_counts = {}
    negative = 0
    zero = 0
    for index, row in enumerate(data):
        code = row[F_CODE]
        if not _CODE_RE.fullmatch(code):
            raise _fail("company_code_invalid")
        period_raw = row[F_PERIOD]
        period_month = _parse_source_period(period_raw)
        date_raw = row[F_REPORT_DATE]
        date_iso = _parse_report_date(date_raw)
        if period_month != expected_period:
            raise _fail("period_mismatch")
        amount = _check_amount(row[F_REVENUE])
        key = (code, period_raw)
        if key in seen:
            raise _fail("duplicate_company_period")
        seen.add(key)
        if amount == "0":
            zero += 1
        elif amount[0] == "-":
            negative += 1
        date_counts[date_iso] = date_counts.get(date_iso, 0) + 1
        observations.append({
            "market": market,
            "source_file_sha256": digest,
            "row_index": index,
            "company_code_raw": code,
            "source_period_raw": period_raw,
            "source_period_month": period_month,
            "report_date_raw": date_raw,
            "report_date_iso": date_iso,
            "monthly_revenue_amount": amount,
            "raw": {name: row[name] for name in FIELDS},
            "unit": None,
            "currency": None,
            "accounting_basis": None,
            "published_at": None,
            "revision_seq": None,
            "issuer_id": None,
            "first_seen_at": None,
            "publication_verified": False,
            "first_seen_verified": False,
            "revision_history_complete": False,
            "readiness": False,
            "blockers": list(BLOCKERS),
        })

    return {
        "schema": SCHEMA,
        "command": "inspect",
        "status": "parsed",
        "profile": PROFILE,
        "proposed": True,
        "market": market,
        "expected_period": expected_period,
        "input_sha256": digest,
        "body_bytes": len(raw),
        "summary": {
            "rows": len(observations),
            "negative_monthly_revenue": negative,
            "zero_monthly_revenue": zero,
            "report_date_counts": date_counts,
        },
        "observations": observations,
        "claims": {
            "source_authenticity_verified": False,
            "historical_availability_verified": False,
            "evidence_independently_verified": False,
            "database_applied": False,
        },
    }


def _read_bounded(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _fail("input_not_regular") from None
        raise _fail("input_unreadable") from None
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            raise _fail("input_unreadable") from None
        if not stat.S_ISREG(st.st_mode):
            raise _fail("input_not_regular")
        if st.st_size == 0:
            raise _fail("input_empty")
        if st.st_size > MAX_BODY_BYTES:
            raise _fail("input_too_large")
        chunks = []
        total = 0
        while total <= MAX_BODY_BYTES:  # may read one byte past the limit
            try:
                chunk = os.read(fd, min(_READ_CHUNK, MAX_BODY_BYTES + 1 - total))
            except OSError:
                raise _fail("input_unreadable") from None
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if total > MAX_BODY_BYTES:
        raise _fail("input_too_large")
    if total == 0:
        raise _fail("input_empty")
    return b"".join(chunks)


def inspect_file(path, expected_sha256, market, expected_period):
    """Read one regular, non-symlink file once (bounded) and parse it."""
    _validate_path(path)
    _validate_core_args(expected_sha256, market, expected_period)
    raw = _read_bounded(path)
    return parse_response(raw, expected_sha256, market, expected_period)


# ---------------------------------------------------------------------- CLI

def _parse_cli(argv):
    if not argv or argv[0] != "inspect":
        raise _fail("invalid_argument")
    rest = list(argv[1:])
    if len(rest) != 2 * len(_OPTIONS):
        raise _fail("invalid_argument")
    values = {}
    for i in range(0, len(rest), 2):
        name = rest[i]
        if name not in _OPTIONS or name in values:
            raise _fail("invalid_argument")
        values[name] = rest[i + 1]
    if set(values) != set(_OPTIONS):
        raise _fail("invalid_argument")
    args = {
        "path": values["--input"],
        "expected_sha256": values["--expected-sha256"],
        "market": values["--market"],
        "expected_period": values["--expected-period"],
    }
    _validate_path(args["path"])
    _validate_core_args(args["expected_sha256"], args["market"], args["expected_period"])
    return args


def _labels(exc):
    stage = getattr(exc, "stage", None)
    code = getattr(exc, "code", None)
    if type(stage) is str and type(code) is str and ERRORS.get(code) == stage:
        return stage, code
    return "internal", "unexpected"


def _exit_code(stage, code):
    if code == "interrupted":
        return 130
    if stage in ("internal", "output"):
        return 4
    return 2


def _report_error(command, stage, code):
    text = json.dumps(
        {
            "schema": ERROR_SCHEMA,
            "command": command,
            "status": "error",
            "stage": stage,
            "code": code,
        },
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ) + "\n"
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except Exception:
        pass
    return _exit_code(stage, code)


def _emit(text):
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except Exception:
        raise _fail("output_failed") from None


def main(argv=None):
    command = None
    try:
        if argv is None:
            argv = sys.argv[1:]
        if type(argv) not in (list, tuple) or any(type(a) is not str for a in argv):
            raise _fail("invalid_argument")
        if argv and argv[0] == "inspect":
            command = "inspect"
        if list(argv) == ["--help"]:
            _emit(HELP_TEXT)
            return 0
        args = _parse_cli(argv)
        result = inspect_file(**args)
        text = json.dumps(
            result,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        _emit(text)
        return 0
    except KeyboardInterrupt:
        return _report_error(command, "internal", "interrupted")
    except ParserFailure as exc:
        stage, code = _labels(exc)
        return _report_error(command, stage, code)
    except Exception:  # unexpected: fixed label only, never exception text
        return _report_error(command, "internal", "unexpected")


if __name__ == "__main__":
    sys.exit(main())
