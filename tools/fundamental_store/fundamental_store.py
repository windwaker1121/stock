#!/usr/bin/env python3
"""Append-only whole-snapshot store for one saved revenue / valuation JSON body.

    python fundamental_store.py inspect --dataset revenue|valuation --input PATH \
        --expected-sha256 HEX --market twse|tpex --expected-key KEY --observed-at UTC
    python fundamental_store.py apply   (same six options, each exactly once)
    python fundamental_store.py init
    python fundamental_store.py --help

One invocation = one observation snapshot of ONE whole market body:

  * Only the parser of the selected dataset is loaded.  Its file is read exactly
    once (regular file, O_NOFOLLOW|O_NONBLOCK, <= 256 KiB), the SHA-256 of those
    bytes is compared with the fixed pin, and only then are the SAME bytes compiled
    and executed as a fresh module (never imported by name, never cached, never
    placed in ``sys.modules``).
  * The input body is read exactly once (regular file, 1..8 MiB) and
    ``parse_response(raw, expected_sha256, market, expected_key)`` is called exactly
    once.  The complete parser result is serialized to canonical bytes WITHOUT any
    modification (``parsed_body``), the manifest is built and serialized, and
    ``snapshot_id = sha256(manifest_bytes)``.  Everything is kept in memory.
  * Only after all of that is the connection factory called (at most once, no
    retry).  The database transaction uses the in-memory bytes only; no file is
    opened or parsed again.

Not done here: legacy ``s_*`` backfill, per-security tables, "head" pointers,
source-revision inference, clock reads, first-seen claims.  ``observed_at`` is a
caller-asserted UTC instant and is NOT verified.  This module is ordinary trusted
code, not a security capability: other writers / DB administrators are not
constrained by it.

Error contract (public API):
  * Known validation / database failures raise ``StoreFailure`` carrying only fixed
    labels: ``code`` (allowlisted), ``stage`` and ``exit_code`` (both derived from
    the code by a fixed table), ``db_may_have_changed`` (False until the connection
    factory has been called, conservatively True from then on) and ``snapshot_id``
    (64 lowercase hex once prepared, else None).
  * Unexpected exceptions and ``KeyboardInterrupt`` propagate unchanged; when
    possible two attributes are attached: ``fundamental_store_db_may_have_changed``
    (bool) and ``fundamental_store_snapshot_id`` (hex or None).
  * The CLI maps everything to a fixed error JSON line on stderr and fixed exit
    codes (0 ok, 2 rejected, 3 database, 4 unexpected/output, 130 interrupted).

Stdlib only; ``psycopg2`` is imported lazily and only by the CLI ``init``/``apply``
connection helper.
"""

import datetime
import errno
import hashlib
import json
import os
import re
import stat
import sys
import types

__all__ = ["StoreFailure", "inspect_source", "apply_source", "init_schema", "main"]

RESULT_SCHEMA = "fundamental-store-result/1"
ERROR_SCHEMA = "fundamental-store-error/1"
MANIFEST_SCHEMA = "fundamental-observation-manifest/1"
OBSERVATION_BASIS = "caller-asserted"

# Directory holding the pinned parsers.  Fixed at import time; tests may point it at
# a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

PARSER_MAX_BYTES = 256 * 1024
RAW_MAX_BYTES = 8 * 1024 * 1024
PARSED_MAX_BYTES = 64 * 1024 * 1024
MANIFEST_MAX_BYTES = 16 * 1024
MAX_SOURCE_ROWS = 20000
_READ_CHUNK = 1 << 20

DATASETS = ("revenue", "valuation")
MARKETS = ("twse", "tpex")
COMMANDS = ("inspect", "apply", "init")

PARSER_PINS = {
    "revenue_json.py": "f9c8efdae767a5e4eac080adfa60ed79874cc22149eb3f803c7ec6260499fa89",
    "valuation_json.py": "8fc631a7697e64e67d8274f8fe7ddf5490af1ef7635e109e27714e8a16c0884a",
}

_PARSERS = {
    "revenue": {
        "file": "revenue_json.py",
        "sha256": PARSER_PINS["revenue_json.py"],
        "schema": "revenue-observation-inspect/1",
        "key_field": "expected_period",
        "profiles": {
            "twse": "tw-monthly-revenue-json-observed/1",
            "tpex": "tw-monthly-revenue-json-observed/1",
        },
    },
    "valuation": {
        "file": "valuation_json.py",
        "sha256": PARSER_PINS["valuation_json.py"],
        "schema": "valuation-observation-inspect/1",
        "key_field": "expected_date",
        "profiles": {
            "twse": "twse-valuation-json-observed/1",
            "tpex": "tpex-valuation-json-observed/1",
        },
    },
}

CLAIM_KEYS = (
    "source_authenticity_verified",
    "historical_availability_verified",
    "evidence_independently_verified",
    "observed_at_verified",
)

SUCCESS_KEYS = (
    "schema", "command", "status",
    "dataset", "market", "expected_key", "observed_at", "observation_basis",
    "snapshot_id", "parser_sha256", "parser_profile",
    "raw_sha256", "raw_bytes", "parsed_sha256", "parsed_bytes", "manifest_bytes",
    "source_rows", "claims",
    "database_applied", "snapshots_inserted", "db_may_have_changed",
)

EXIT_OK = 0
EXIT_REJECTED = 2
EXIT_DATABASE = 3
EXIT_UNEXPECTED = 4
EXIT_INTERRUPTED = 130

# Fixed code -> (stage, exit code).  Stage and exit are never taken from anywhere else.
ERRORS = {
    "invalid_argument": ("argument", EXIT_REJECTED),
    "parser_unreadable": ("parser", EXIT_REJECTED),
    "parser_not_regular": ("parser", EXIT_REJECTED),
    "parser_too_large": ("parser", EXIT_REJECTED),
    "parser_hash_mismatch": ("parser", EXIT_REJECTED),
    "parser_load_failed": ("parser", EXIT_REJECTED),
    "parser_result_invalid": ("parser", EXIT_UNEXPECTED),
    "input_unreadable": ("input", EXIT_REJECTED),
    "input_not_regular": ("input", EXIT_REJECTED),
    "input_empty": ("input", EXIT_REJECTED),
    "input_too_large": ("input", EXIT_REJECTED),
    "source_hash_mismatch": ("source", EXIT_REJECTED),
    "source_rejected": ("source", EXIT_REJECTED),
    "parsed_too_large": ("serialize", EXIT_REJECTED),
    "manifest_too_large": ("serialize", EXIT_REJECTED),
    "env_missing": ("environment", EXIT_REJECTED),
    "env_invalid": ("environment", EXIT_REJECTED),
    "driver_unavailable": ("environment", EXIT_REJECTED),
    "connect_failed": ("connect", EXIT_DATABASE),
    "session_failed": ("session", EXIT_DATABASE),
    "schema_missing": ("schema", EXIT_REJECTED),
    "schema_incompatible": ("schema", EXIT_REJECTED),
    "identity_conflict": ("identity", EXIT_REJECTED),
    "conflict_row_missing": ("identity", EXIT_REJECTED),
    "readback_mismatch": ("identity", EXIT_REJECTED),
    "database_failed": ("database", EXIT_DATABASE),
    "database_result_invalid": ("database", EXIT_DATABASE),
    "commit_failed": ("commit", EXIT_DATABASE),
    "close_failed": ("close", EXIT_DATABASE),
    "output_failed": ("output", EXIT_UNEXPECTED),
    "unexpected": ("internal", EXIT_UNEXPECTED),
    "interrupted": ("internal", EXIT_INTERRUPTED),
}

_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_MONTH_RE = re.compile(r"([0-9]{4})-([0-9]{2})", re.ASCII)
_DATE_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", re.ASCII)
_UTC_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{6})Z",
    re.ASCII,
)
_PORT_RE = re.compile(r"[1-9][0-9]{0,4}", re.ASCII)

_OPTIONS = (
    "--dataset",
    "--input",
    "--expected-sha256",
    "--market",
    "--expected-key",
    "--observed-at",
)

ENV_KEYS = ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER",
            "POSTGRES_PASSWORD")

HELP_TEXT = (
    "usage: fundamental_store.py inspect --dataset revenue|valuation --input PATH "
    "--expected-sha256 HEX --market twse|tpex --expected-key KEY "
    "--observed-at YYYY-MM-DDTHH:MM:SS.ffffffZ\n"
    "       fundamental_store.py apply   (same six options)\n"
    "       fundamental_store.py init\n"
    "       fundamental_store.py --help\n"
    "\n"
    "KEY: revenue YYYY-MM, valuation YYYY-MM-DD. Every option exactly once; no '=' "
    "forms, abbreviations or defaults. observed_at is caller-asserted UTC, not verified.\n"
    "inspect reads no environment and no database. init/apply require POSTGRES_HOST, "
    "POSTGRES_PORT, POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD (no .env, no DSN).\n"
    "apply stores one whole-market snapshot into stock_observation.snapshot_v1 "
    "(append-only; identical snapshot_id is compared and left unchanged).\n"
    "Exit: 0 ok, 2 rejected (argument/source/pin/environment/schema/identity), "
    "3 database, 4 unexpected/output, 130 interrupted.\n"
)


# --------------------------------------------------------------------------
# Failure / context
# --------------------------------------------------------------------------


def _is_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


class StoreFailure(Exception):
    """Known failure with fixed labels only (never input, paths or driver text)."""

    def __init__(self, code, db_may_have_changed=False, snapshot_id=None):
        if type(code) is not str or code not in ERRORS:
            code = "unexpected"
        super().__init__(code)
        self._code = code
        self._db_may_have_changed = db_may_have_changed is True
        self._snapshot_id = snapshot_id if _is_hex64(snapshot_id) else None

    @property
    def code(self):
        return self._code

    @property
    def stage(self):
        return ERRORS[self._code][0]

    @property
    def exit_code(self):
        return ERRORS[self._code][1]

    @property
    def db_may_have_changed(self):
        return self._db_may_have_changed

    @property
    def snapshot_id(self):
        return self._snapshot_id

    def __str__(self):
        return "%s:%s" % (self.stage, self._code)


class _Ctx:
    """Per-call progress record (internal)."""

    def __init__(self, command=None):
        self.command = command
        self.factory_called = False
        self.snapshot_id = None


def _fail(code, ctx):
    return StoreFailure(code, ctx.factory_called is True, ctx.snapshot_id)


def _tag(exc, ctx):
    try:
        exc.fundamental_store_db_may_have_changed = ctx.factory_called is True
        exc.fundamental_store_snapshot_id = ctx.snapshot_id
    except Exception:
        pass


def _claims():
    return {key: False for key in CLAIM_KEYS}


def _canonical_bytes(obj):
    return (json.dumps(obj, ensure_ascii=True, allow_nan=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


# --------------------------------------------------------------------------
# Argument validation (always before any read or connect)
# --------------------------------------------------------------------------


def _valid_key(dataset, key):
    if type(key) is not str:
        return False
    if dataset == "revenue":
        m = _MONTH_RE.fullmatch(key)
        if m is None:
            return False
        year, month = int(m.group(1)), int(m.group(2))
        return 1 <= year <= 9999 and 1 <= month <= 12
    m = _DATE_RE.fullmatch(key)
    if m is None:
        return False
    year = int(m.group(1))
    if not 1 <= year <= 9999:
        return False
    try:
        datetime.date(year, int(m.group(2)), int(m.group(3)))
    except ValueError:
        return False
    return True


def _valid_observed_at(value):
    if type(value) is not str:
        return False
    m = _UTC_RE.fullmatch(value)
    if m is None:
        return False
    parts = [int(g) for g in m.groups()]
    if not 1 <= parts[0] <= 9999:
        return False
    try:  # rejects 24:00, :60 (no leap seconds), Feb 30, ...
        datetime.datetime(*parts)
    except ValueError:
        return False
    return True


def _valid_path(path):
    if type(path) is not str or path == "" or "\x00" in path:
        return False
    try:
        os.fsencode(path)
    except (UnicodeError, ValueError):
        return False
    return True


def _validate_source_args(input_path, expected_sha256, dataset, market, expected_key,
                          observed_at):
    if type(dataset) is not str or dataset not in DATASETS:
        raise StoreFailure("invalid_argument")
    if type(market) is not str or market not in MARKETS:
        raise StoreFailure("invalid_argument")
    if not _is_hex64(expected_sha256):
        raise StoreFailure("invalid_argument")
    if not _valid_key(dataset, expected_key):
        raise StoreFailure("invalid_argument")
    if not _valid_observed_at(observed_at):
        raise StoreFailure("invalid_argument")
    if not _valid_path(input_path):
        raise StoreFailure("invalid_argument")


# --------------------------------------------------------------------------
# Bounded single reads
# --------------------------------------------------------------------------


def _read_regular(path, limit, prefix):
    """Read one regular, non-symlink file once, at most ``limit`` bytes."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise StoreFailure(prefix + "_unreadable")
    flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.fsencode(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StoreFailure(prefix + "_not_regular") from None
        raise StoreFailure(prefix + "_unreadable") from None
    except (UnicodeError, ValueError):
        raise StoreFailure(prefix + "_unreadable") from None
    code = None
    data = b""
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                code = prefix + "_not_regular"
            elif info.st_size > limit:
                code = prefix + "_too_large"
            else:
                chunks, total = [], 0
                while total <= limit:  # may read one byte past the limit
                    chunk = os.read(fd, min(_READ_CHUNK, limit + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > limit:
                    code = prefix + "_too_large"
                else:
                    data = b"".join(chunks)
        except OSError:
            code = prefix + "_unreadable"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if code is not None:
        raise StoreFailure(code)
    return data


def _load_parser(dataset):
    """Read the selected pinned parser once, verify, then exec the SAME bytes."""
    spec = _PARSERS[dataset]
    path = os.path.join(SCRIPT_DIR, spec["file"])
    raw = _read_regular(path, PARSER_MAX_BYTES, "parser")
    if hashlib.sha256(raw).hexdigest() != spec["sha256"]:
        raise StoreFailure("parser_hash_mismatch")
    module = types.ModuleType("_fundamental_store_pinned_" + dataset)
    module.__file__ = path
    failed = False
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        failed = True
    if failed:
        raise StoreFailure("parser_load_failed")
    failure_cls = getattr(module, "ParserFailure", None)
    if (
        not callable(getattr(module, "parse_response", None))
        or not isinstance(failure_cls, type)
        or not issubclass(failure_cls, Exception)
    ):
        raise StoreFailure("parser_load_failed")
    return module


# --------------------------------------------------------------------------
# Prepare (all reads, hashing, parsing and serialization; no env, no DB)
# --------------------------------------------------------------------------


class _Prepared:
    """In-memory snapshot (internal; not a capability, not part of the API)."""

    __slots__ = ("dataset", "market", "expected_key", "observed_at", "parser_sha256",
                 "parser_profile", "raw_sha256", "parsed_sha256", "source_rows",
                 "raw_body", "parsed_body", "manifest_body", "snapshot_id")

    def row(self):
        """Values in the fixed column order of stock_observation.snapshot_v1."""
        return (
            self.snapshot_id, self.dataset, self.market, self.expected_key,
            self.observed_at, OBSERVATION_BASIS, self.parser_sha256,
            self.parser_profile, self.raw_sha256, self.parsed_sha256,
            self.source_rows, self.raw_body, self.parsed_body, self.manifest_body,
        )


def _is_str(value, expected):
    return type(value) is str and value == expected


def _check_parsed(result, dataset, market, expected_key, raw_sha, raw_len):
    """Shape check of the parser result (read only, never modified)."""
    spec = _PARSERS[dataset]
    if type(result) is not dict:
        raise StoreFailure("parser_result_invalid")
    body_bytes = result.get("body_bytes")
    summary = result.get("summary")
    observations = result.get("observations")
    claims = result.get("claims")
    rows = summary.get("rows") if type(summary) is dict else None
    ok = (
        _is_str(result.get("schema"), spec["schema"])
        and _is_str(result.get("command"), "inspect")
        and _is_str(result.get("status"), "parsed")
        and _is_str(result.get("profile"), spec["profiles"][market])
        and _is_str(result.get("market"), market)
        and _is_str(result.get(spec["key_field"]), expected_key)
        and _is_str(result.get("input_sha256"), raw_sha)
        and type(body_bytes) is int and body_bytes == raw_len
        and type(rows) is int and 1 <= rows <= MAX_SOURCE_ROWS
        and type(observations) is list and len(observations) == rows
        and type(claims) is dict and claims.get("database_applied") is False
    )
    if not ok:
        raise StoreFailure("parser_result_invalid")
    return rows, result["profile"]


def _prepare(input_path, expected_sha256, dataset, market, expected_key, observed_at,
             ctx):
    _validate_source_args(input_path, expected_sha256, dataset, market, expected_key,
                          observed_at)
    parser = _load_parser(dataset)
    raw = _read_regular(input_path, RAW_MAX_BYTES, "input")
    if len(raw) == 0:
        raise StoreFailure("input_empty")
    raw_sha = hashlib.sha256(raw).hexdigest()
    if raw_sha != expected_sha256:
        raise StoreFailure("source_hash_mismatch")

    failure_cls = parser.ParserFailure
    rejected = False
    result = None
    try:
        result = parser.parse_response(raw, expected_sha256, market, expected_key)
    except failure_cls:
        rejected = True
    if rejected:
        raise StoreFailure("source_rejected")

    source_rows, profile = _check_parsed(result, dataset, market, expected_key, raw_sha,
                                         len(raw))
    try:
        parsed_body = _canonical_bytes(result)
    except (TypeError, ValueError, RecursionError):
        raise StoreFailure("parser_result_invalid") from None
    if len(parsed_body) > PARSED_MAX_BYTES:
        raise StoreFailure("parsed_too_large")
    parsed_sha = hashlib.sha256(parsed_body).hexdigest()

    spec = _PARSERS[dataset]
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "dataset": dataset,
        "market": market,
        "expected_key": expected_key,
        "observed_at": observed_at,
        "observation_basis": OBSERVATION_BASIS,
        "parser_sha256": spec["sha256"],
        "parser_profile": profile,
        "raw_sha256": raw_sha,
        "raw_bytes": len(raw),
        "parsed_sha256": parsed_sha,
        "parsed_bytes": len(parsed_body),
        "source_rows": source_rows,
        "claims": _claims(),
    }
    manifest_body = _canonical_bytes(manifest)
    if len(manifest_body) > MANIFEST_MAX_BYTES:
        raise StoreFailure("manifest_too_large")

    prep = _Prepared()
    prep.dataset = dataset
    prep.market = market
    prep.expected_key = expected_key
    prep.observed_at = observed_at
    prep.parser_sha256 = spec["sha256"]
    prep.parser_profile = profile
    prep.raw_sha256 = raw_sha
    prep.parsed_sha256 = parsed_sha
    prep.source_rows = source_rows
    prep.raw_body = raw
    prep.parsed_body = parsed_body
    prep.manifest_body = manifest_body
    prep.snapshot_id = hashlib.sha256(manifest_body).hexdigest()
    ctx.snapshot_id = prep.snapshot_id
    return prep


# --------------------------------------------------------------------------
# Database (fixed SQL only; values always parameterized)
# --------------------------------------------------------------------------

SCHEMA_NAME = "stock_observation"
TABLE_NAME = "snapshot_v1"

COLUMNS = (
    ("snapshot_id", "text"),
    ("dataset", "text"),
    ("market", "text"),
    ("expected_key", "text"),
    ("observed_at", "text"),
    ("observation_basis", "text"),
    ("parser_sha256", "text"),
    ("parser_profile", "text"),
    ("raw_sha256", "text"),
    ("parsed_sha256", "text"),
    ("source_rows", "integer"),
    ("raw_body", "bytea"),
    ("parsed_body", "bytea"),
    ("manifest_body", "bytea"),
)
_COLUMN_LIST = ", ".join(name for name, _ in COLUMNS)

# (attname, format_type, attnotnull, atthasdef, attidentity, attgenerated)
EXPECTED_COLUMNS = tuple((name, pgtype, True, False, "", "") for name, pgtype in COLUMNS)

_HEX_CHECK = "~ '^[0123456789abcdef]{64}$'"

SQL_SEARCH_PATH = "SET LOCAL search_path TO pg_catalog, pg_temp"
SQL_ISOLATION = "SELECT pg_catalog.current_setting('transaction_isolation')"
SQL_CREATE_SCHEMA = "CREATE SCHEMA IF NOT EXISTS stock_observation"
SQL_CREATE_TABLE = (
    "CREATE TABLE IF NOT EXISTS stock_observation.snapshot_v1 (\n"
    "    snapshot_id TEXT NOT NULL,\n"
    "    dataset TEXT NOT NULL,\n"
    "    market TEXT NOT NULL,\n"
    "    expected_key TEXT NOT NULL,\n"
    "    observed_at TEXT NOT NULL,\n"
    "    observation_basis TEXT NOT NULL,\n"
    "    parser_sha256 TEXT NOT NULL,\n"
    "    parser_profile TEXT NOT NULL,\n"
    "    raw_sha256 TEXT NOT NULL,\n"
    "    parsed_sha256 TEXT NOT NULL,\n"
    "    source_rows INTEGER NOT NULL,\n"
    "    raw_body BYTEA NOT NULL,\n"
    "    parsed_body BYTEA NOT NULL,\n"
    "    manifest_body BYTEA NOT NULL,\n"
    "    CONSTRAINT snapshot_v1_pkey PRIMARY KEY (snapshot_id),\n"
    "    CONSTRAINT snapshot_v1_snapshot_id_hex CHECK (snapshot_id " + _HEX_CHECK + "),\n"
    "    CONSTRAINT snapshot_v1_dataset_allowed CHECK (dataset IN ('revenue', 'valuation')),\n"
    "    CONSTRAINT snapshot_v1_market_allowed CHECK (market IN ('twse', 'tpex')),\n"
    "    CONSTRAINT snapshot_v1_observation_basis_fixed CHECK "
    "(observation_basis = 'caller-asserted'),\n"
    "    CONSTRAINT snapshot_v1_parser_sha256_hex CHECK (parser_sha256 " + _HEX_CHECK + "),\n"
    "    CONSTRAINT snapshot_v1_raw_sha256_hex CHECK (raw_sha256 " + _HEX_CHECK + "),\n"
    "    CONSTRAINT snapshot_v1_parsed_sha256_hex CHECK (parsed_sha256 " + _HEX_CHECK + "),\n"
    "    CONSTRAINT snapshot_v1_source_rows_range CHECK (source_rows BETWEEN 1 AND 20000),\n"
    "    CONSTRAINT snapshot_v1_raw_body_size CHECK "
    "(octet_length(raw_body) BETWEEN 1 AND 8388608),\n"
    "    CONSTRAINT snapshot_v1_parsed_body_size CHECK "
    "(octet_length(parsed_body) BETWEEN 1 AND 67108864),\n"
    "    CONSTRAINT snapshot_v1_manifest_body_size CHECK "
    "(octet_length(manifest_body) BETWEEN 1 AND 16384)\n"
    ")"
)
SQL_RELATION = (
    "SELECT c.relkind, c.relpersistence"
    " FROM pg_catalog.pg_class AS c"
    " JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace"
    " WHERE n.nspname = %s AND c.relname = %s"
)
SQL_COLUMNS = (
    "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod),"
    " a.attnotnull, a.atthasdef, a.attidentity, a.attgenerated"
    " FROM pg_catalog.pg_attribute AS a"
    " JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid"
    " JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace"
    " WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped"
    " ORDER BY a.attnum"
)
SQL_PRIMARY_KEY = (
    "SELECT a.attname"
    " FROM pg_catalog.pg_constraint AS con"
    " JOIN pg_catalog.pg_class AS c ON c.oid = con.conrelid"
    " JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace"
    " JOIN pg_catalog.pg_attribute AS a"
    " ON a.attrelid = c.oid AND a.attnum = ANY (con.conkey)"
    " WHERE n.nspname = %s AND c.relname = %s AND con.contype = 'p'"
    " ORDER BY a.attnum"
)
SQL_SELECT = (
    "SELECT " + _COLUMN_LIST
    + " FROM stock_observation.snapshot_v1 WHERE snapshot_id = %s"
)
SQL_INSERT = (
    "INSERT INTO stock_observation.snapshot_v1 (" + _COLUMN_LIST + ") VALUES ("
    + ", ".join(["%s"] * len(COLUMNS))
    + ") ON CONFLICT (snapshot_id) DO NOTHING RETURNING snapshot_id"
)


def _execute(cur, sql, params, ctx):
    try:
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)
    except Exception:
        raise _fail("database_failed", ctx) from None


def _fetch(cur, sql, params, ctx):
    try:
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)
        rows = cur.fetchall()
    except Exception:
        raise _fail("database_failed", ctx) from None
    if type(rows) is not list:
        raise _fail("database_result_invalid", ctx)
    out = []
    for row in rows:
        if type(row) is not tuple:
            raise _fail("database_result_invalid", ctx)
        out.append(row)
    return out


def _exact_rows(rows, expected):
    """Equality with exact element types (so 1 is not True, b'' is not '')."""
    if len(rows) != len(expected):
        return False
    for row, want in zip(rows, expected):
        if len(row) != len(want):
            return False
        for got, exp in zip(row, want):
            if type(got) is not type(exp) or got != exp:
                return False
    return True


def _guard(cur, ctx):
    """Simple catalog read guard; NOT a full schema/constraint/security attestation."""
    names = (SCHEMA_NAME, TABLE_NAME)
    relation = _fetch(cur, SQL_RELATION, names, ctx)
    if not relation:
        raise _fail("schema_missing", ctx)
    if not _exact_rows(relation, (("r", "p"),)):  # ordinary, persistent table
        raise _fail("schema_incompatible", ctx)
    if not _exact_rows(_fetch(cur, SQL_COLUMNS, names, ctx), EXPECTED_COLUMNS):
        raise _fail("schema_incompatible", ctx)
    if not _exact_rows(_fetch(cur, SQL_PRIMARY_KEY, names, ctx), (("snapshot_id",),)):
        raise _fail("schema_incompatible", ctx)


def _row_matches(row, prep):
    expected = prep.row()
    if len(row) != len(expected):
        return False
    for (_name, pgtype), got, want in zip(COLUMNS, row, expected):
        if pgtype == "bytea":
            if isinstance(got, memoryview):
                got = got.tobytes()
            elif type(got) in (bytes, bytearray):
                got = bytes(got)
            else:
                return False
        if type(got) is not type(want) or got != want:
            return False
    return True


def _select(cur, prep, ctx):
    rows = _fetch(cur, SQL_SELECT, (prep.snapshot_id,), ctx)
    if len(rows) > 1:
        raise _fail("database_result_invalid", ctx)
    return rows


def _apply_body(prep):
    def body(cur, ctx):
        _guard(cur, ctx)
        rows = _select(cur, prep, ctx)
        if rows:
            if _row_matches(rows[0], prep):
                return "already_present"
            raise _fail("identity_conflict", ctx)
        returned = _fetch(cur, SQL_INSERT, prep.row(), ctx)
        if _exact_rows(returned, ((prep.snapshot_id,),)):
            # Read back what the database now holds for this id (trigger/rule rewrite).
            rows = _select(cur, prep, ctx)
            if len(rows) != 1 or not _row_matches(rows[0], prep):
                raise _fail("readback_mismatch", ctx)
            return "inserted"
        if returned:
            raise _fail("database_result_invalid", ctx)
        # Nothing returned: a competitor committed the same id.  READ COMMITTED: this
        # next statement sees it.  Never assume success from "no row".
        rows = _select(cur, prep, ctx)
        if not rows:
            raise _fail("conflict_row_missing", ctx)
        if not _row_matches(rows[0], prep):
            raise _fail("identity_conflict", ctx)
        return "already_present"
    return body


def _init_body(cur, ctx):
    _execute(cur, SQL_CREATE_SCHEMA, None, ctx)
    _execute(cur, SQL_CREATE_TABLE, None, ctx)
    _guard(cur, ctx)
    return "initialized"


def _cleanup(conn):
    # Best effort; secondary errors never replace the primary failure.
    for name in ("rollback", "close"):
        try:
            getattr(conn, name)()
        except BaseException:
            pass


def _transaction(conn, ctx, body):
    try:
        conn.set_session(isolation_level="READ COMMITTED", autocommit=False)
        autocommit = conn.autocommit
    except Exception:
        raise _fail("session_failed", ctx) from None
    if autocommit is not False:
        raise _fail("session_failed", ctx)
    try:
        cur = conn.cursor()
    except Exception:
        raise _fail("database_failed", ctx) from None
    _execute(cur, SQL_SEARCH_PATH, None, ctx)
    if not _exact_rows(_fetch(cur, SQL_ISOLATION, None, ctx), (("read committed",),)):
        raise _fail("session_failed", ctx)
    value = body(cur, ctx)
    try:
        conn.commit()
    except Exception:
        raise _fail("commit_failed", ctx) from None
    return value


def _run_db(factory, ctx, body):
    """Call the factory once (no retry), run one transaction, commit once, close."""
    ctx.factory_called = True
    try:
        conn = factory()
    except Exception:
        raise _fail("connect_failed", ctx) from None
    if conn is None:
        raise _fail("connect_failed", ctx)
    try:
        value = _transaction(conn, ctx, body)
    except BaseException:
        _cleanup(conn)
        raise
    try:
        conn.close()
    except Exception:
        # Best-effort only (a second close is allowed; no reconnect/retry).  Data is
        # already committed; rollback here cannot undo it.
        _cleanup(conn)
        raise _fail("close_failed", ctx) from None
    except BaseException:
        _cleanup(conn)
        raise
    return value


# --------------------------------------------------------------------------
# Results / public API
# --------------------------------------------------------------------------


def _success(command, status, prep, database_applied, inserted, db_changed):
    result = {key: None for key in SUCCESS_KEYS}
    result.update({
        "schema": RESULT_SCHEMA,
        "command": command,
        "status": status,
        "claims": _claims(),
        "database_applied": database_applied,
        "snapshots_inserted": inserted,
        "db_may_have_changed": db_changed,
    })
    if prep is not None:
        result.update({
            "dataset": prep.dataset,
            "market": prep.market,
            "expected_key": prep.expected_key,
            "observed_at": prep.observed_at,
            "observation_basis": OBSERVATION_BASIS,
            "snapshot_id": prep.snapshot_id,
            "parser_sha256": prep.parser_sha256,
            "parser_profile": prep.parser_profile,
            "raw_sha256": prep.raw_sha256,
            "raw_bytes": len(prep.raw_body),
            "parsed_sha256": prep.parsed_sha256,
            "parsed_bytes": len(prep.parsed_body),
            "manifest_bytes": len(prep.manifest_body),
            "source_rows": prep.source_rows,
        })
    return result


def _inspect(args, ctx):
    prep = _prepare(*args, ctx)
    return _success("inspect", "prepared", prep, False, 0, False)


def _apply(args, connection_factory, ctx):
    _validate_source_args(*args)
    if not callable(connection_factory):
        raise StoreFailure("invalid_argument")
    prep = _prepare(*args, ctx)
    status = _run_db(connection_factory, ctx, _apply_body(prep))
    return _success("apply", status, prep, True, 1 if status == "inserted" else 0, True)


def _init(connection_factory, ctx):
    if not callable(connection_factory):
        raise StoreFailure("invalid_argument")
    status = _run_db(connection_factory, ctx, _init_body)
    return _success("init", status, None, True, 0, True)


def inspect_source(input_path, expected_sha256, dataset, market, expected_key, observed_at):
    """Read/verify/parse/serialize once; no environment, no database, no writes."""
    ctx = _Ctx("inspect")
    try:
        return _inspect((input_path, expected_sha256, dataset, market, expected_key,
                         observed_at), ctx)
    except StoreFailure:
        raise
    except BaseException as exc:
        _tag(exc, ctx)
        raise


def apply_source(input_path, expected_sha256, dataset, market, expected_key, observed_at,
                 connection_factory):
    """Prepare fully in memory, then call ``connection_factory()`` at most once."""
    ctx = _Ctx("apply")
    try:
        return _apply((input_path, expected_sha256, dataset, market, expected_key,
                       observed_at), connection_factory, ctx)
    except StoreFailure:
        raise
    except BaseException as exc:
        _tag(exc, ctx)
        raise


def init_schema(connection_factory):
    """Explicitly create schema/table IF NOT EXISTS (one transaction), then guard."""
    ctx = _Ctx("init")
    try:
        return _init(connection_factory, ctx)
    except StoreFailure:
        raise
    except BaseException as exc:
        _tag(exc, ctx)
        raise


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _read_postgres_env(environ):
    values = {}
    for key in ENV_KEYS:
        try:
            value = environ[key]
        except KeyError:
            raise StoreFailure("env_missing") from None
        if type(value) is not str or value == "":
            raise StoreFailure("env_invalid")
        if "\x00" in value or "\r" in value or "\n" in value:
            raise StoreFailure("env_invalid")
        values[key] = value
    port = values["POSTGRES_PORT"]
    if _PORT_RE.fullmatch(port) is None or not 1 <= int(port) <= 65535:
        raise StoreFailure("env_invalid")
    return {
        "host": values["POSTGRES_HOST"],
        "port": int(port),
        "dbname": values["POSTGRES_DB"],
        "user": values["POSTGRES_USER"],
        "password": values["POSTGRES_PASSWORD"],
    }


def _scrub_libpq_environment():
    # libpq would otherwise honour PG* variables (PGOPTIONS, PGSSLMODE, ...).
    for key in [k for k in os.environ if k.startswith("PG")]:
        try:
            del os.environ[key]
        except KeyError:
            pass


def _cli_connection_factory(environ):
    """Validate the five variables, import psycopg2, return a zero-arg factory."""
    params = _read_postgres_env(environ)
    try:
        import psycopg2  # lazy: only for CLI init/apply
    except ImportError:
        raise StoreFailure("driver_unavailable") from None
    connect = psycopg2.connect

    def factory():
        _scrub_libpq_environment()
        return connect(host=params["host"], port=params["port"], dbname=params["dbname"],
                       user=params["user"], password=params["password"],
                       connect_timeout=5)

    return factory


def _parse_cli(args):
    """Return (command, source_args_tuple_or_None).  Never echoes values."""
    if not args or args[0] not in COMMANDS:
        raise StoreFailure("invalid_argument")
    command = args[0]
    rest = args[1:]
    if command == "init":
        if rest:
            raise StoreFailure("invalid_argument")
        return command, None
    if len(rest) != 2 * len(_OPTIONS):
        raise StoreFailure("invalid_argument")
    values = {}
    for i in range(0, len(rest), 2):
        name = rest[i]
        if name not in _OPTIONS or name in values:
            raise StoreFailure("invalid_argument")
        values[name] = rest[i + 1]
    source = (values["--input"], values["--expected-sha256"], values["--dataset"],
              values["--market"], values["--expected-key"], values["--observed-at"])
    _validate_source_args(*source)
    return command, source


def _classify(failure, ctx):
    code = failure.code if isinstance(failure, StoreFailure) else "unexpected"
    if type(code) is not str or code not in ERRORS:
        code = "unexpected"
    stage, exit_code = ERRORS[code]
    db = ctx.factory_called is True or (
        isinstance(failure, StoreFailure) and failure.db_may_have_changed is True)
    sid = failure.snapshot_id if isinstance(failure, StoreFailure) else None
    if not _is_hex64(sid):
        sid = ctx.snapshot_id if _is_hex64(ctx.snapshot_id) else None
    return stage, code, exit_code, db, sid


def _report(ctx, failure):
    stage, code, exit_code, db, sid = _classify(failure, ctx)
    command = ctx.command if ctx.command in COMMANDS else None
    obj = {
        "schema": ERROR_SCHEMA,
        "command": command,
        "status": "error",
        "stage": stage,
        "code": code,
        "db_may_have_changed": db,
        "snapshot_id": sid,
    }
    try:
        sys.stderr.write(_canonical_bytes(obj).decode("ascii"))
        sys.stderr.flush()
    except Exception:
        pass  # the exit status still reports the failure
    return exit_code


def _write_stdout(text, ctx):
    failed = False
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except Exception:
        failed = True
    if failed:
        raise _fail("output_failed", ctx)


def main(argv=None):
    ctx = _Ctx()
    try:
        args = sys.argv[1:] if argv is None else argv
        if type(args) not in (list, tuple) or any(type(a) is not str for a in args):
            raise StoreFailure("invalid_argument")
        args = list(args)
        if args and args[0] in COMMANDS:
            ctx.command = args[0]
        if args == ["--help"]:
            _write_stdout(HELP_TEXT, ctx)
            return EXIT_OK
        command, source = _parse_cli(args)
        if command == "inspect":
            result = _inspect(source, ctx)
        elif command == "apply":
            factory = _cli_connection_factory(os.environ)
            result = _apply(source, factory, ctx)
        else:
            factory = _cli_connection_factory(os.environ)
            result = _init(factory, ctx)
        try:
            line = _canonical_bytes(result).decode("ascii")
        except Exception:
            raise _fail("output_failed", ctx) from None
        _write_stdout(line, ctx)
        return EXIT_OK
    except StoreFailure as failure:
        return _report(ctx, failure)
    except KeyboardInterrupt:
        return _report(ctx, StoreFailure("interrupted"))
    except Exception:
        return _report(ctx, StoreFailure("unexpected"))


if __name__ == "__main__":
    raise SystemExit(main())
