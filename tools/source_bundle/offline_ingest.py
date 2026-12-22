#!/usr/bin/env python3
"""Thin fail-closed offline CLI: local files -> archived text -> parser -> receipt.

Commands (exact)::

    python offline_ingest.py inspect --manifest PATH --expected-manifest-sha256 HEX
    python offline_ingest.py apply   --manifest PATH --expected-manifest-sha256 HEX
    python offline_ingest.py init    --universe PATH --expected-universe-sha256 HEX

Success: one JSON line on stdout, exit 0.  Failure: one JSON line on stderr,
stdout empty, exit 2 (input/usage/dependency), 3 (database), 4 (unexpected),
130 (interrupted).  Error output never contains exception text, paths, input
values or environment values.

The four pinned modules in ``<script dir>/dependencies`` are read once per
command with bounded reads, all four SHA-256 values are verified, and only then
are the verified bytes compiled and executed as fresh module objects.  They are
never imported by name from ``sys.path``.

Public helpers (stable names for tests; none of them writes stdout/stderr):

    main(argv=None) -> int
    build_parser() -> argparse.ArgumentParser
    read_bounded_file(path, limit, stage) -> bytes
    strict_json_loads(raw, stage) -> object
    validate_manifest(doc) -> dict
    parse_universe_bytes(raw, stage="universe") -> (tuple_of_sorted_ids, semantic_sha256)
    semantic_universe_sha256(sorted_ids) -> str
    read_dependency_sources(dep_dir=None) -> dict[name, bytes]
    exec_dependencies(sources) -> Dependencies
    load_pinned_dependencies(dep_dir=None) -> Dependencies
    load_manifest_inputs(manifest_path, expected_sha256, ctx) -> Inputs
    prepare_inputs(inputs, deps, ctx) -> Prepared
    read_postgres_env(environ=None) -> dict
    run_inspect / run_apply / run_init (path, expected_sha256, ctx) -> dict
    CliFailure  (exception carrying stage/code/exit_code; never carries input)
    Context     (command, stage, batches_completed, db_started)

Only the Python standard library is imported at module import time and the
module performs no file, environment, network or database access on import.
"""

import argparse
import datetime
import functools
import hashlib
import json
import math
import os
import re
import stat
import sys
import types
from collections import namedtuple

__all__ = [
    "main",
    "build_parser",
    "read_bounded_file",
    "strict_json_loads",
    "validate_manifest",
    "parse_universe_bytes",
    "semantic_universe_sha256",
    "read_dependency_sources",
    "exec_dependencies",
    "load_pinned_dependencies",
    "load_manifest_inputs",
    "prepare_inputs",
    "read_postgres_env",
    "run_inspect",
    "run_apply",
    "run_init",
    "CliFailure",
    "Context",
]

# --------------------------------------------------------------------------
# Fixed constants
# --------------------------------------------------------------------------

INPUT_SCHEMA = "offline-quote-input/1"
RESULT_SCHEMA = "offline-quote-result/1"
ERROR_SCHEMA = "offline-quote-error/1"

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_DATABASE = 3
EXIT_UNEXPECTED = 4
EXIT_INTERRUPTED = 130

KIB = 1024
MIB = 1024 * 1024
MANIFEST_MAX_BYTES = 64 * KIB
UNIVERSE_MAX_BYTES = 256 * KIB
DEPENDENCY_MAX_BYTES = 256 * KIB
UTF8_BODY_MAX_BYTES = 8 * MIB
ARCHIVE_MAX_BYTES = 16 * MIB
_READ_CHUNK = 1 * MIB

UNIVERSE_MAX_IDS = 10000
BATCH_SIZE = 100
MAX_REVISION = 2147483647

MARKETS = ("twse", "tpex")
UNIVERSE_BASENAME = "universe.json"
ENCODING_UTF8 = "utf8"
ENCODING_LEGACY = "legacy-string-base64"
_MARKET_SUFFIX = {ENCODING_UTF8: ".txt", ENCODING_LEGACY: ".archive"}
_MARKET_CAP = {ENCODING_UTF8: UTF8_BODY_MAX_BYTES, ENCODING_LEGACY: ARCHIVE_MAX_BYTES}

_ENV_KEYS = (
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
)

# Pinned dependency hashes (lowercase hex SHA-256 of the exact file bytes).
DEPENDENCY_SHA256 = {
    "archive": "ac63e269868c8ab50970f0cf29f9384cb4bf17616cd1c3507d6e9d390513ad48",
    "quotes": "c95657ce0e334023296f393055367eac9cd03ab3a2a7f085400ba92fe390a29f",
    "ingestion": "150049c81af18d760817ecff864d59a70fcabfd424d703d2118906a3dea4fedf",
    "receipts": "fe785398d794e288cf6458378b7b99c778ea1927c8f1c52a308e8bdaa0f8e5b8",
}
# Execution order: receipts imports ingestion, so ingestion precedes it.
DEPENDENCY_ORDER = ("archive", "quotes", "ingestion", "receipts")

# None means "<directory of this file>/dependencies", resolved at call time.
# Tests may point this at a copy; production never changes it.
DEPENDENCY_DIR = None

_COMMANDS = ("inspect", "apply", "init")

_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII
)
_DATE_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", re.ASCII)
_OBSERVED_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{6})Z",
    re.ASCII,
)
_UNIVERSE_ID_RE = re.compile(r"[0-9]{3,12}", re.ASCII)
_SQLSTATE_RE = re.compile(r"[0-9A-Z]{5}", re.ASCII)

_MANIFEST_KEYS = frozenset(("schema", "event", "universe", "markets"))
_EVENT_KEYS = frozenset(
    ("event_id", "source_date", "revision", "parent_event_id", "observed_at")
)
_UNIVERSE_REF_KEYS = frozenset(("path", "sha256"))
_MARKETS_KEYS = frozenset(MARKETS)
_MARKET_KEYS = frozenset(("path", "encoding", "sha256", "text_sha256"))

_CLAIMS = (
    ("historical_availability_verified", False),
    ("source_authenticity_verified", False),
    ("production_deployed", False),
)

# Fixed stage labels and error codes.  Nothing outside these sets is emitted.
STAGES = frozenset(
    (
        "arguments",
        "manifest",
        "universe",
        "twse",
        "tpex",
        "dependencies",
        "decode",
        "parse",
        "prepare",
        "environment",
        "connect",
        "submit",
        "bootstrap",
        "receipts",
        "output",
        "internal",
    )
)

_PARSE_CODES = {
    c: "parse_" + c
    for c in (
        "input", "limit", "format", "header", "date",
        "row", "numeric", "duplicate", "truncated", "footer",
    )
}
_ARCHIVE_CODES = {
    c: "archive_" + c
    for c in (
        "type", "size", "base64", "protocol", "frame",
        "opcode", "length", "memo", "terminator", "utf8",
    )
}
_CONFLICT_CODES = {
    "event_id_reused": "event_conflict_event_id_reused",
    "stale_or_missing_parent": "event_conflict_stale_or_missing_parent",
}

CODES = frozenset(
    (
        "usage_error",
        "hash_format_invalid",
        "file_unreadable",
        "file_not_regular",
        "file_too_large",
        "hash_mismatch",
        "json_invalid",
        "schema_invalid",
        "universe_invalid",
        "dependency_hash_mismatch",
        "dependency_load_failed",
        "utf8_invalid",
        "archive_rejected",
        "text_hash_mismatch",
        "parse_rejected",
        "report_mismatch",
        "no_selected_rows",
        "prepare_rejected",
        "input_rejected",
        "env_missing",
        "connection_config_invalid",
        "connection_failed",
        "event_conflict",
        "schema_mismatch",
        "database_failure",
        "unexpected_result",
        "output_failed",
        "unexpected",
        "interrupted",
    )
    + tuple(_PARSE_CODES.values())
    + tuple(_ARCHIVE_CODES.values())
    + tuple(_CONFLICT_CODES.values())
)


# --------------------------------------------------------------------------
# Failure / context
# --------------------------------------------------------------------------


class CliFailure(Exception):
    """A handled failure.  Carries only fixed labels, never input or messages."""

    def __init__(self, stage, code, exit_code=EXIT_INPUT, *, unknown=False, sqlstate=None):
        if stage not in STAGES:
            stage = "internal"
        if code not in CODES:
            code = "unexpected"
        if exit_code not in (EXIT_INPUT, EXIT_DATABASE, EXIT_UNEXPECTED, EXIT_INTERRUPTED):
            exit_code = EXIT_UNEXPECTED
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.exit_code = exit_code
        self.unknown = bool(unknown)
        self.sqlstate = _valid_sqlstate(sqlstate)


class Context:
    """Mutable progress record used for error reporting."""

    def __init__(self):
        self.command = None
        self.stage = "arguments"
        self.batches_completed = 0
        self.db_started = False


def _valid_sqlstate(value):
    if type(value) is str and _SQLSTATE_RE.fullmatch(value) is not None:
        return value
    return None


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _claims():
    return {key: value for key, value in _CLAIMS}


# --------------------------------------------------------------------------
# Argument parsing (never echoes arguments)
# --------------------------------------------------------------------------


class _UsageError(Exception):
    pass


class _ParserExit(Exception):
    def __init__(self, status):
        super().__init__("parser exit")
        self.status = status


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401 - argparse hook
        # The argparse message may contain unknown arguments or values.
        raise _UsageError()

    def exit(self, status=0, message=None):
        # Only reached for --help (status 0); the message is never printed.
        raise _ParserExit(status)


class _StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise _UsageError()
        setattr(namespace, self.dest, values)


def build_parser():
    parser = _Parser(
        prog="offline_ingest.py",
        description=(
            "Offline, fail-closed quote ingestion: verify local files, decode, "
            "parse both markets and build or submit one versioned receipt event. "
            "Database settings come only from POSTGRES_HOST/PORT/DB/USER/PASSWORD."
        ),
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(
        dest="command", required=True, metavar="{inspect,apply,init}", parser_class=_Parser
    )
    for name, text in (
        ("inspect", "verify and prepare an event; never connects to a database"),
        ("apply", "verify, prepare and submit one event (single transaction, no retry)"),
    ):
        sp = sub.add_parser(name, help=text, description=text, allow_abbrev=False)
        sp.add_argument("--manifest", required=True, action=_StoreOnce, metavar="PATH",
                        help="input manifest (offline-quote-input/1)")
        sp.add_argument("--expected-manifest-sha256", required=True, action=_StoreOnce,
                        metavar="HEX", dest="expected_sha256",
                        help="lowercase hex SHA-256 of the manifest bytes")
    text = "create or verify stock tables in batches of 100, then the receipt schema"
    sp = sub.add_parser("init", help=text, description=text, allow_abbrev=False)
    sp.add_argument("--universe", required=True, action=_StoreOnce, metavar="PATH",
                    help="universe JSON file (list of stock ids)")
    sp.add_argument("--expected-universe-sha256", required=True, action=_StoreOnce,
                    metavar="HEX", dest="expected_sha256",
                    help="lowercase hex SHA-256 of the universe file bytes")
    return parser


def _check_expected_hash(value):
    if type(value) is not str or _HEX64_RE.fullmatch(value) is None:
        raise CliFailure("arguments", "hash_format_invalid", EXIT_INPUT)
    return value


# --------------------------------------------------------------------------
# Bounded file reading
# --------------------------------------------------------------------------


def read_bounded_file(path, limit, stage):
    """Read one regular file at ``path`` (final component not a symlink).

    Opened once with O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC, checked with fstat,
    rejected if larger than ``limit`` before or during the read (the read is
    bounded to ``limit + 1`` bytes so growth after fstat is detected).
    """
    if type(path) is not str or not path or "\x00" in path:
        raise CliFailure(stage, "file_unreadable", EXIT_INPUT)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    fd = -1
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        fd = -1
    if fd < 0:
        raise CliFailure(stage, "file_unreadable", EXIT_INPUT)
    code = None
    data = b""
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            info = None
        if info is None:
            code = "file_unreadable"
        elif not stat.S_ISREG(info.st_mode):
            code = "file_not_regular"
        elif info.st_size > limit:
            code = "file_too_large"
        else:
            chunks = []
            total = 0
            read_failed = False
            while total <= limit:
                try:
                    chunk = os.read(fd, min(_READ_CHUNK, limit + 1 - total))
                except OSError:
                    read_failed = True
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if read_failed:
                code = "file_unreadable"
            elif total > limit:
                code = "file_too_large"
            else:
                data = b"".join(chunks)
    finally:
        os.close(fd)
    if code is not None:
        raise CliFailure(stage, code, EXIT_INPUT)
    return data


# --------------------------------------------------------------------------
# Strict JSON
# --------------------------------------------------------------------------


def _object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_name):
    raise ValueError("non-finite constant")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def strict_json_loads(raw, stage):
    """Strict UTF-8 JSON: no BOM, duplicates, NaN/Infinity, overflow or trailing data."""
    if type(raw) is not bytes:
        raise CliFailure(stage, "json_invalid", EXIT_INPUT)
    text = None
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise CliFailure(stage, "json_invalid", EXIT_INPUT)
    ok = False
    doc = None
    try:
        doc = json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
        ok = True
    except (ValueError, RecursionError):
        ok = False
    if not ok:
        raise CliFailure(stage, "json_invalid", EXIT_INPUT)
    return doc


# --------------------------------------------------------------------------
# Manifest / universe validation
# --------------------------------------------------------------------------


def _exact_dict(value, keys):
    return type(value) is dict and set(value) == keys


def _is_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


def _is_uuid(value):
    return type(value) is str and _UUID_RE.fullmatch(value) is not None


def _parse_source_date(value):
    if type(value) is not str:
        return None
    match = _DATE_RE.fullmatch(value)
    if match is None:
        return None
    result = None
    try:
        result = datetime.date(*(int(part) for part in match.groups()))
    except ValueError:
        result = None
    if result is None or result.isoformat() != value:
        return None
    return result


def _parse_observed_at(value):
    if type(value) is not str:
        return None
    match = _OBSERVED_RE.fullmatch(value)
    if match is None:
        return None
    result = None
    try:
        result = datetime.datetime(
            *(int(part) for part in match.groups()), tzinfo=datetime.timezone.utc
        )
    except ValueError:
        result = None
    return result


def validate_manifest(doc):
    """Validate the decoded manifest and return a normalized dict."""

    def invalid():
        return CliFailure("manifest", "schema_invalid", EXIT_INPUT)

    if not _exact_dict(doc, _MANIFEST_KEYS):
        raise invalid()
    if type(doc["schema"]) is not str or doc["schema"] != INPUT_SCHEMA:
        raise invalid()

    event = doc["event"]
    if not _exact_dict(event, _EVENT_KEYS):
        raise invalid()
    event_id = event["event_id"]
    if not _is_uuid(event_id):
        raise invalid()
    source_date = _parse_source_date(event["source_date"])
    if source_date is None:
        raise invalid()
    revision = event["revision"]
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
        raise invalid()
    parent = event["parent_event_id"]
    if revision == 1:
        if parent is not None:
            raise invalid()
    else:
        if not _is_uuid(parent) or parent == event_id:
            raise invalid()
    observed_at = _parse_observed_at(event["observed_at"])
    if observed_at is None:
        raise invalid()

    universe = doc["universe"]
    if not _exact_dict(universe, _UNIVERSE_REF_KEYS):
        raise invalid()
    if type(universe["path"]) is not str or universe["path"] != UNIVERSE_BASENAME:
        raise invalid()
    if not _is_hex64(universe["sha256"]):
        raise invalid()

    markets = doc["markets"]
    if not _exact_dict(markets, _MARKETS_KEYS):
        raise invalid()
    normalized_markets = {}
    for market in MARKETS:
        entry = markets[market]
        if not _exact_dict(entry, _MARKET_KEYS):
            raise invalid()
        encoding = entry["encoding"]
        if type(encoding) is not str or encoding not in _MARKET_SUFFIX:
            raise invalid()
        expected_path = market + _MARKET_SUFFIX[encoding]
        if type(entry["path"]) is not str or entry["path"] != expected_path:
            raise invalid()
        if not _is_hex64(entry["sha256"]) or not _is_hex64(entry["text_sha256"]):
            raise invalid()
        normalized_markets[market] = {
            "path": expected_path,
            "encoding": encoding,
            "sha256": entry["sha256"],
            "text_sha256": entry["text_sha256"],
        }

    return {
        "event_id": event_id,
        "source_date": source_date,
        "revision": revision,
        "parent_event_id": parent,
        "observed_at": observed_at,
        "universe_path": UNIVERSE_BASENAME,
        "universe_file_sha256": universe["sha256"],
        "markets": normalized_markets,
    }


def semantic_universe_sha256(sorted_ids):
    """SHA-256 of the compact ASCII JSON list of sorted ids (not the file hash)."""
    payload = json.dumps(list(sorted_ids), ensure_ascii=True, separators=(",", ":"))
    return _sha256(payload.encode("ascii"))


def parse_universe_bytes(raw, stage="universe"):
    """Return (sorted tuple of ids, semantic sha256) from verified universe bytes."""
    doc = strict_json_loads(raw, stage)
    if type(doc) is not list or not doc or len(doc) > UNIVERSE_MAX_IDS:
        raise CliFailure(stage, "universe_invalid", EXIT_INPUT)
    seen = set()
    for item in doc:
        if type(item) is not str or _UNIVERSE_ID_RE.fullmatch(item) is None:
            raise CliFailure(stage, "universe_invalid", EXIT_INPUT)
        if item in seen:
            raise CliFailure(stage, "universe_invalid", EXIT_INPUT)
        seen.add(item)
    ids = tuple(sorted(seen))
    return ids, semantic_universe_sha256(ids)


# --------------------------------------------------------------------------
# Pinned dependencies
# --------------------------------------------------------------------------

Dependencies = namedtuple("Dependencies", "archive quotes ingestion receipts")

_MISSING = object()


def _dependency_dir():
    if DEPENDENCY_DIR is not None:
        return DEPENDENCY_DIR
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "dependencies")


def read_dependency_sources(dep_dir=None):
    """Read all four dependency files and verify every hash; execute nothing."""
    directory = _dependency_dir() if dep_dir is None else dep_dir
    sources = {}
    for name in DEPENDENCY_ORDER:
        data = read_bounded_file(
            os.path.join(directory, name + ".py"), DEPENDENCY_MAX_BYTES, "dependencies"
        )
        if _sha256(data) != DEPENDENCY_SHA256[name]:
            raise CliFailure("dependencies", "dependency_hash_mismatch", EXIT_INPUT)
        sources[name] = data
    return sources


def _unsafe_path_entries():
    """sys.path entries that point at the cwd or this script's directory."""
    unsafe = {"", "."}
    cwd = None
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None  # no usable cwd; "" and "." are excluded regardless
    if cwd is not None:
        unsafe.add(os.path.realpath(cwd))
    unsafe.add(os.path.realpath(os.path.dirname(os.path.abspath(__file__))))
    return unsafe


def _filtered_sys_path(entries):
    unsafe = _unsafe_path_entries()
    kept = []
    for entry in entries:
        if type(entry) is not str or entry in unsafe:
            continue
        if os.path.realpath(entry) in unsafe:
            continue
        kept.append(entry)
    return kept


def exec_dependencies(sources):
    """Compile and execute already verified dependency bytes as fresh modules.

    The bytes are re-hashed here.  While executing, the four names are
    registered in ``sys.modules`` (so receipts' ``import ingestion`` binds the
    verified module) and ``sys.path`` excludes the cwd and script directory
    (affects only the third-party runtime import of psycopg2).  Both are
    restored afterwards.
    """
    if type(sources) is not dict or set(sources) != set(DEPENDENCY_ORDER):
        raise CliFailure("dependencies", "dependency_load_failed", EXIT_INPUT)
    for name in DEPENDENCY_ORDER:
        data = sources[name]
        if type(data) is not bytes or _sha256(data) != DEPENDENCY_SHA256[name]:
            raise CliFailure("dependencies", "dependency_hash_mismatch", EXIT_INPUT)

    saved_modules = {name: sys.modules.get(name, _MISSING) for name in DEPENDENCY_ORDER}
    saved_path = list(sys.path)
    modules = {}
    failed = False
    try:
        sys.path[:] = _filtered_sys_path(saved_path)
        for name in DEPENDENCY_ORDER:
            code = compile(
                sources[name], "<pinned dependency %s.py>" % name, "exec", dont_inherit=True
            )
            module = types.ModuleType(name)
            module.__loader__ = None
            module.__spec__ = None
            sys.modules[name] = module
            exec(code, module.__dict__)
            modules[name] = module
    except Exception:
        failed = True
    finally:
        sys.path[:] = saved_path
        for name, previous in saved_modules.items():
            if previous is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    if failed:
        raise CliFailure("dependencies", "dependency_load_failed", EXIT_INPUT)
    if getattr(modules["receipts"], "ingestion", None) is not modules["ingestion"]:
        raise CliFailure("dependencies", "dependency_load_failed", EXIT_INPUT)
    return Dependencies(**modules)


def load_pinned_dependencies(dep_dir=None):
    """Verify all four, then execute them.  Called afresh by every command."""
    return exec_dependencies(read_dependency_sources(dep_dir))


# --------------------------------------------------------------------------
# Manifest inputs
# --------------------------------------------------------------------------

Inputs = namedtuple(
    "Inputs",
    "manifest_sha256 event_id source_date revision parent_event_id observed_at "
    "universe universe_file_sha256 universe_sha256 markets",
)
MarketInput = namedtuple("MarketInput", "name encoding data text_sha256")
Prepared = namedtuple("Prepared", "event rows report prepared")


def load_manifest_inputs(manifest_path, expected_sha256, ctx):
    """Read+verify manifest, universe and both market files; no dependency use.

    Every raw hash is verified before any of the bodies is decoded.
    """
    ctx.stage = "arguments"
    expected = _check_expected_hash(expected_sha256)

    ctx.stage = "manifest"
    raw = read_bounded_file(manifest_path, MANIFEST_MAX_BYTES, "manifest")
    manifest_sha256 = _sha256(raw)
    if manifest_sha256 != expected:
        raise CliFailure("manifest", "hash_mismatch", EXIT_INPUT)
    spec = validate_manifest(strict_json_loads(raw, "manifest"))
    base = os.path.dirname(manifest_path)

    ctx.stage = "universe"
    universe_raw = read_bounded_file(
        os.path.join(base, spec["universe_path"]), UNIVERSE_MAX_BYTES, "universe"
    )
    if _sha256(universe_raw) != spec["universe_file_sha256"]:
        raise CliFailure("universe", "hash_mismatch", EXIT_INPUT)

    markets = {}
    for market in MARKETS:
        ctx.stage = market
        entry = spec["markets"][market]
        data = read_bounded_file(
            os.path.join(base, entry["path"]), _MARKET_CAP[entry["encoding"]], market
        )
        if _sha256(data) != entry["sha256"]:
            raise CliFailure(market, "hash_mismatch", EXIT_INPUT)
        markets[market] = MarketInput(market, entry["encoding"], data, entry["text_sha256"])

    # All raw hashes verified; decoding starts only now.
    ctx.stage = "universe"
    universe, universe_sha256 = parse_universe_bytes(universe_raw, "universe")

    return Inputs(
        manifest_sha256=manifest_sha256,
        event_id=spec["event_id"],
        source_date=spec["source_date"],
        revision=spec["revision"],
        parent_event_id=spec["parent_event_id"],
        observed_at=spec["observed_at"],
        universe=universe,
        universe_file_sha256=spec["universe_file_sha256"],
        universe_sha256=universe_sha256,
        markets=markets,
    )


def _decode_market(deps, market_input):
    stage = market_input.name
    if market_input.encoding == ENCODING_UTF8:
        text = None
        try:
            text = market_input.data.decode("utf-8", "strict")
        except UnicodeDecodeError:
            text = None
        if text is None:
            raise CliFailure(stage, "utf8_invalid", EXIT_INPUT)
        return text
    archive_error = deps.archive.ArchiveError
    code = None
    text = None
    try:
        text = deps.archive.decode_legacy_string(market_input.data)
    except archive_error as exc:
        raw_code = getattr(exc, "code", None)
        code = _ARCHIVE_CODES.get(raw_code, "archive_rejected") if type(raw_code) is str \
            else "archive_rejected"
    if code is not None:
        raise CliFailure(stage, code, EXIT_INPUT)
    if type(text) is not str:
        raise CliFailure(stage, "unexpected_result", EXIT_UNEXPECTED)
    return text


def _report_matches(report, rows, inputs, quotes):
    if type(report) is not dict or type(rows) is not list:
        return False
    iso = inputs.source_date.isoformat()
    if (
        report.get("schema") != quotes.DAY_SCHEMA
        or report.get("requested_date") != iso
        or report.get("universe_sha256") != inputs.universe_sha256
        or report.get("selected_rows") != len(rows)
    ):
        return False
    market_reports = report.get("market_reports")
    if type(market_reports) is not dict or set(market_reports) != _MARKETS_KEYS:
        return False
    for market in MARKETS:
        mr = market_reports[market]
        if (
            type(mr) is not dict
            or mr.get("schema") != quotes.SINGLE_SCHEMA
            or mr.get("market") != market
            or mr.get("requested_date") != iso
            or mr.get("reported_date") != iso
            or mr.get("universe_sha256") != inputs.universe_sha256
            or mr.get("source_text_sha256") != inputs.markets[market].text_sha256
        ):
            return False
    return True


def prepare_inputs(inputs, deps, ctx):
    """Decode, verify text hashes, parse both markets once, prepare_event."""
    texts = {}
    for market in MARKETS:
        ctx.stage = market
        text = _decode_market(deps, inputs.markets[market])
        if _sha256(text.encode("utf-8")) != inputs.markets[market].text_sha256:
            raise CliFailure(market, "text_hash_mismatch", EXIT_INPUT)
        texts[market] = text

    ctx.stage = "parse"
    quotes = deps.quotes
    parse_code = None
    rows = report = None
    try:
        rows, report = quotes.parse_day(
            texts["twse"], texts["tpex"], inputs.source_date, list(inputs.universe)
        )
    except quotes.ParseError as exc:
        raw_code = getattr(exc, "code", None)
        parse_code = _PARSE_CODES.get(raw_code, "parse_rejected") if type(raw_code) is str \
            else "parse_rejected"
    if parse_code is not None:
        raise CliFailure("parse", parse_code, EXIT_INPUT)
    if not _report_matches(report, rows, inputs, quotes):
        raise CliFailure("parse", "report_mismatch", EXIT_UNEXPECTED)

    market_reports = report["market_reports"]
    event = {
        "event_id": inputs.event_id,
        "source_date": inputs.source_date,
        "revision": inputs.revision,
        "parent_event_id": inputs.parent_event_id,
        "observed_at": inputs.observed_at,
        "parser_profile": quotes.SINGLE_SCHEMA,
        "universe_sha256": report["universe_sha256"],
        "twse_sha256": market_reports["twse"]["source_text_sha256"],
        "tpex_sha256": market_reports["tpex"]["source_text_sha256"],
    }

    ctx.stage = "prepare"
    prepare_code = None
    prepared = None
    try:
        prepared = deps.receipts.prepare_event(event, rows)
    except deps.ingestion.InputError:
        prepare_code = "no_selected_rows" if not rows else "prepare_rejected"
    if prepare_code is not None:
        raise CliFailure("prepare", prepare_code, EXIT_INPUT)
    if (
        type(prepared) is not dict
        or set(prepared) != {"metadata", "payload_sha256", "submitted"}
        or prepared["submitted"] != len(rows)
    ):
        raise CliFailure("prepare", "unexpected_result", EXIT_UNEXPECTED)
    return Prepared(event=event, rows=rows, report=report, prepared=prepared)


# --------------------------------------------------------------------------
# Database plumbing
# --------------------------------------------------------------------------


def read_postgres_env(environ=None):
    """Exactly the five POSTGRES_* strings; no PG*, no .env, no defaults."""
    source = os.environ if environ is None else environ
    env = {}
    for key in _ENV_KEYS:
        value = source.get(key)
        if type(value) is not str or not value:
            raise CliFailure("environment", "env_missing", EXIT_INPUT)
        env[key] = value
    return env


def _scrub_libpq_environment():
    """Remove PG* variables from this process so libpq cannot use them as defaults."""
    for key in [k for k in os.environ if k.startswith("PG")]:
        del os.environ[key]


class _ConnectionFactory:
    """Zero-argument connect callable; one attempt, no delay, explicit env."""

    def __init__(self, ingestion_module, env, ctx):
        self._connect_from_env = ingestion_module.connect_from_env
        self._env = dict(env)
        self._ctx = ctx
        self.called = False
        self.opened = False
        self.total_calls = 0

    def reset(self):
        self.called = False
        self.opened = False

    def __call__(self):
        self.called = True
        self.total_calls += 1
        self._ctx.db_started = True
        connection = self._connect_from_env(self._env, attempts=1, delay=0)
        self.opened = True
        return connection


def _classify_db_exception(exc, deps, factory, stage):
    ingestion = deps.ingestion
    receipts = deps.receipts
    if isinstance(exc, receipts.EventConflict):
        kind = getattr(exc, "kind", None)
        code = _CONFLICT_CODES.get(kind, "event_conflict") if type(kind) is str \
            else "event_conflict"
        return CliFailure(stage, code, EXIT_DATABASE, unknown=False)
    if not factory.called:
        if isinstance(exc, ingestion.InputError):
            return CliFailure(stage, "input_rejected", EXIT_INPUT, unknown=False)
        return CliFailure(stage, "unexpected", EXIT_UNEXPECTED, unknown=False)
    if not factory.opened:
        if isinstance(exc, ingestion.InputError):
            return CliFailure("connect", "connection_config_invalid", EXIT_INPUT, unknown=False)
        if isinstance(exc, ingestion.ConnectionFailure):
            return CliFailure("connect", "connection_failed", EXIT_DATABASE, unknown=False)
    if isinstance(exc, (receipts.SchemaMismatch, ingestion.SchemaMismatch)):
        return CliFailure(stage, "schema_mismatch", EXIT_DATABASE, unknown=True)
    if isinstance(exc, ingestion.DatabaseFailure):
        return CliFailure(
            stage, "database_failure", EXIT_DATABASE, unknown=True,
            sqlstate=getattr(exc, "sqlstate", None),
        )
    if isinstance(exc, ingestion.IngestionError):
        return CliFailure(stage, "database_failure", EXIT_DATABASE, unknown=True)
    return CliFailure(stage, "unexpected", EXIT_UNEXPECTED, unknown=True)


def _call_db(operation, deps, factory, stage):
    """Run one database operation exactly once; map failures to fixed codes."""
    factory.reset()
    failure = None
    try:
        result = operation()
    except Exception as exc:  # KeyboardInterrupt propagates to main
        failure = _classify_db_exception(exc, deps, factory, stage)
    else:
        return result
    raise failure from None


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def _event_result(command, status, inputs, prep):
    return {
        "schema": RESULT_SCHEMA,
        "command": command,
        "status": status,
        "manifest_sha256": inputs.manifest_sha256,
        "prepared": prep.prepared,
        "parser_report": prep.report,
        "claims": _claims(),
    }


def run_inspect(manifest_path, expected_sha256, ctx):
    inputs = load_manifest_inputs(manifest_path, expected_sha256, ctx)
    ctx.stage = "dependencies"
    deps = load_pinned_dependencies()
    prep = prepare_inputs(inputs, deps, ctx)
    return _event_result("inspect", "prepared", inputs, prep)


def run_apply(manifest_path, expected_sha256, ctx):
    inputs = load_manifest_inputs(manifest_path, expected_sha256, ctx)
    ctx.stage = "dependencies"
    deps = load_pinned_dependencies()
    prep = prepare_inputs(inputs, deps, ctx)

    ctx.stage = "environment"
    env = read_postgres_env()
    _scrub_libpq_environment()
    factory = _ConnectionFactory(deps.ingestion, env, ctx)

    ctx.stage = "submit"
    receipt = _call_db(
        functools.partial(deps.receipts.submit_event, factory, prep.event, prep.rows),
        deps, factory, "submit",
    )
    status = receipt.get("status") if type(receipt) is dict else None
    if type(status) is not str or status not in ("applied", "already_applied"):
        raise CliFailure("submit", "unexpected_result", EXIT_UNEXPECTED, unknown=True)
    result = _event_result("apply", status, inputs, prep)
    result["receipt"] = receipt
    return result


def _is_str_list(value):
    return type(value) is list and all(type(item) is str for item in value)


def run_init(universe_path, expected_sha256, ctx):
    ctx.stage = "arguments"
    expected = _check_expected_hash(expected_sha256)

    ctx.stage = "universe"
    raw = read_bounded_file(universe_path, UNIVERSE_MAX_BYTES, "universe")
    universe_file_sha256 = _sha256(raw)
    if universe_file_sha256 != expected:
        raise CliFailure("universe", "hash_mismatch", EXIT_INPUT)
    ids, universe_sha256 = parse_universe_bytes(raw, "universe")

    ctx.stage = "dependencies"
    deps = load_pinned_dependencies()

    ctx.stage = "environment"
    env = read_postgres_env()
    _scrub_libpq_environment()
    factory = _ConnectionFactory(deps.ingestion, env, ctx)

    created = 0
    checked = 0
    for start in range(0, len(ids), BATCH_SIZE):
        batch = list(ids[start:start + BATCH_SIZE])
        ctx.stage = "bootstrap"
        result = _call_db(
            functools.partial(deps.ingestion.bootstrap, factory, batch),
            deps, factory, "bootstrap",
        )
        # bootstrap returned: this batch's transaction committed.
        ctx.batches_completed += 1
        if (
            type(result) is not dict
            or not _is_str_list(result.get("tables_created"))
            or not _is_str_list(result.get("tables_checked"))
        ):
            raise CliFailure("bootstrap", "unexpected_result", EXIT_UNEXPECTED, unknown=True)
        created += len(result["tables_created"])
        checked += len(result["tables_checked"])

    ctx.stage = "receipts"
    receipt_schema = _call_db(
        functools.partial(deps.receipts.initialize_receipts, factory),
        deps, factory, "receipts",
    )
    if (
        type(receipt_schema) is not dict
        or set(receipt_schema) != {"schema_created", "tables_created"}
        or type(receipt_schema["schema_created"]) is not bool
        or not _is_str_list(receipt_schema["tables_created"])
    ):
        raise CliFailure("receipts", "unexpected_result", EXIT_UNEXPECTED, unknown=True)

    return {
        "schema": RESULT_SCHEMA,
        "command": "init",
        "status": "initialized",
        "universe_file_sha256": universe_file_sha256,
        "universe_sha256": universe_sha256,
        "universe_size": len(ids),
        "batch_size": BATCH_SIZE,
        "batches_completed": ctx.batches_completed,
        "tables_created_count": created,
        "tables_checked_count": checked,
        "receipt_schema": receipt_schema,
        "claims": _claims(),
    }


# --------------------------------------------------------------------------
# Output and entry point
# --------------------------------------------------------------------------


def _json_line(obj):
    return json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"


def _report_failure(ctx, failure):
    obj = {
        "schema": ERROR_SCHEMA,
        "status": "error",
        "command": ctx.command if ctx.command in _COMMANDS else None,
        "stage": failure.stage,
        "code": failure.code,
        "database_outcome_may_be_unknown": bool(failure.unknown),
        "batches_completed": ctx.batches_completed if type(ctx.batches_completed) is int else 0,
        "sqlstate": failure.sqlstate,
    }
    try:
        sys.stderr.write(_json_line(obj))
        sys.stderr.flush()
    except (OSError, ValueError):
        # stderr unusable; the nonzero exit status still reports the failure.
        return failure.exit_code
    return failure.exit_code


_RUNNERS = {"inspect": run_inspect, "apply": run_apply, "init": run_init}


def main(argv=None):
    ctx = Context()
    try:
        args_list = sys.argv[1:] if argv is None else list(argv)
        if args_list and type(args_list[0]) is str and args_list[0] in _COMMANDS:
            ctx.command = args_list[0]
        try:
            args = build_parser().parse_args(args_list)
        except _ParserExit as exc:
            return exc.status if type(exc.status) is int else EXIT_INPUT
        except _UsageError:
            args = None
        if args is None:
            raise CliFailure("arguments", "usage_error", EXIT_INPUT)
        ctx.command = args.command
        target = args.universe if args.command == "init" else args.manifest
        result = _RUNNERS[args.command](target, args.expected_sha256, ctx)

        ctx.stage = "output"
        line = None
        try:
            line = _json_line(result)
        except (ValueError, TypeError):
            line = None
        if line is None:
            raise CliFailure("output", "output_failed", EXIT_UNEXPECTED, unknown=ctx.db_started)
        write_failed = False
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            write_failed = True
        if write_failed:
            raise CliFailure("output", "output_failed", EXIT_UNEXPECTED, unknown=ctx.db_started)
        return EXIT_OK
    except CliFailure as failure:
        return _report_failure(ctx, failure)
    except KeyboardInterrupt:
        return _report_failure(
            ctx, CliFailure(ctx.stage, "interrupted", EXIT_INTERRUPTED, unknown=ctx.db_started)
        )
    except Exception:
        return _report_failure(
            ctx, CliFailure(ctx.stage, "unexpected", EXIT_UNEXPECTED, unknown=ctx.db_started)
        )


if __name__ == "__main__":
    raise SystemExit(main())
