#!/usr/bin/env python3
"""Offline revenue observation bundle: build and audit (stdlib only).

    python revenue_observation.py build --input PATH --expected-sha256 HEX \
        --market twse|tpex --expected-period YYYY-MM --observed-at UTC --output DIR
    python revenue_observation.py audit --manifest PATH --expected-manifest-sha256 HEX
    python revenue_observation.py --help

Keeps one saved raw body, the fixed parser's canonical output and a manifest as
three files (raw.bin, parsed.json, manifest.json).  No network, database,
environment, clock or randomness.  The only dependency is the hash-pinned
``revenue_json.py`` next to this file; it is read once per build/audit, hashed,
compiled from the SAME bytes and executed as a fresh module (never imported by
name, never taken from a bundle or from the user).

``observed_at`` is caller-asserted and unverified.  Nothing here proves source
authenticity, historical availability or first-seen time.  Return values are
plain data, not authority objects.

Exit codes: 0 ok, 2 argument/dependency/source/manifest/schema/audit rejection,
4 output failure or unexpected error, 130 interrupt.  Error JSON (stderr) holds
fixed labels only: never paths, input content or exception text.
"""

import hashlib
import json
import os
import re
import stat
import sys
import types

__all__ = ["build_bundle", "audit_bundle", "main", "BundleFailure"]

RESULT_SCHEMA = "revenue-observation-result/1"
ERROR_SCHEMA = "revenue-observation-error/1"
MANIFEST_SCHEMA = "revenue-observation-bundle/1"
MODE = "offline-saved-body"
OBSERVATION_BASIS = "caller-asserted"
PARSER_PROFILE = "tw-monthly-revenue-json-observed/1"

PIN_NAME = "revenue_json.py"
PARSER_SHA256 = "f9c8efdae767a5e4eac080adfa60ed79874cc22149eb3f803c7ec6260499fa89"
PIN_MAX_BYTES = 256 * 1024
# Directory holding the pinned parser: fixed at import time next to this file.
# Tests may point it at a copy; callers/bundles can never choose it.
_PIN_DIR = os.path.dirname(os.path.realpath(__file__))

RAW_NAME = "raw.bin"
PARSED_NAME = "parsed.json"
MANIFEST_NAME = "manifest.json"
PENDING_NAME = "manifest.pending"
RAW_MAX_BYTES = 8 * 1024 * 1024
PARSED_MAX_BYTES = 64 * 1024 * 1024
MANIFEST_MAX_BYTES = 16384

EXIT_REJECT, EXIT_OUTPUT, EXIT_INTERRUPTED = 2, 4, 130

_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_PERIOD_RE = re.compile(r"([0-9]{4})-([0-9]{2})", re.ASCII)
_OBSERVED_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{6})Z",
    re.ASCII,
)
_MARKETS = ("twse", "tpex")
_CLAIM_KEYS = (
    "source_authenticity_verified",
    "historical_availability_verified",
    "evidence_independently_verified",
    "observed_at_verified",
    "database_applied",
)
_MANIFEST_KEYS = frozenset((
    "schema", "mode", "market", "expected_period", "observed_at", "observation_basis",
    "parser_sha256", "parser_profile", "raw", "parsed", "semantic_evidence_ref", "claims",
))
_MEMBER_KEYS = frozenset(("path", "sha256", "bytes"))

_COMMANDS = {
    "build": ("--input", "--expected-sha256", "--market", "--expected-period",
              "--observed-at", "--output"),
    "audit": ("--manifest", "--expected-manifest-sha256"),
}

STAGES = frozenset((
    "arguments", "dependencies", "input", "hash", "manifest", "bundle", "parse",
    "prepare", "output", "internal",
))
# code -> exit code (fixed per label)
_EXIT_BY_CODE = {
    "invalid_argument": EXIT_REJECT,
    "file_unreadable": EXIT_REJECT,
    "file_not_regular": EXIT_REJECT,
    "file_empty": EXIT_REJECT,
    "file_too_large": EXIT_REJECT,
    "hash_mismatch": EXIT_REJECT,
    "bom_present": EXIT_REJECT,
    "utf8_invalid": EXIT_REJECT,
    "json_invalid": EXIT_REJECT,
    "schema_invalid": EXIT_REJECT,
    "not_canonical": EXIT_REJECT,
    "dependency_hash_mismatch": EXIT_REJECT,
    "dependency_load_failed": EXIT_REJECT,
    "bundle_entries_invalid": EXIT_REJECT,
    "raw_mismatch": EXIT_REJECT,
    "parsed_mismatch": EXIT_REJECT,
    "parse_rejected": EXIT_REJECT,
    "parsed_too_large": EXIT_REJECT,
    "manifest_too_large": EXIT_REJECT,
    "output_exists": EXIT_OUTPUT,
    "output_parent_missing": EXIT_OUTPUT,
    "output_failed": EXIT_OUTPUT,
    "unexpected_result": EXIT_OUTPUT,
    "unexpected": EXIT_OUTPUT,
    "interrupted": EXIT_INTERRUPTED,
}

HELP_TEXT = (
    "usage: revenue_observation.py build --input PATH --expected-sha256 HEX "
    "--market twse|tpex --expected-period YYYY-MM --observed-at UTC --output DIR\n"
    "       revenue_observation.py audit --manifest PATH --expected-manifest-sha256 HEX\n"
    "Offline revenue observation bundle. observed_at is caller-asserted and unverified.\n"
    "No network, database, environment or clock access. audit never writes.\n"
)


class BundleFailure(Exception):
    """Handled failure carrying only fixed labels (never input content)."""

    def __init__(self, stage, code, output_reserved=False, manifest_may_exist=False):
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.exit_code = _EXIT_BY_CODE.get(code, EXIT_OUTPUT)
        self.output_reserved = output_reserved
        self.manifest_may_exist = manifest_may_exist


class _Ctx:
    def __init__(self):
        self.reserved = False  # os.mkdir of the output succeeded
        self.manifest = False  # a manifest link was (or may have been) attempted


class _Reject(ValueError):
    pass


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _claims():
    return {key: False for key in _CLAIM_KEYS}


def _canonical(obj):
    """Canonical JSON: UTF-8 bytes plus exactly one newline."""
    try:
        text = json.dumps(obj, ensure_ascii=True, allow_nan=False, sort_keys=True,
                          separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        raise BundleFailure("prepare", "unexpected_result") from None
    return text.encode("utf-8") + b"\n"


# --------------------------------------------------------------------------
# Argument validation
# --------------------------------------------------------------------------


def _bad_arg():
    return BundleFailure("arguments", "invalid_argument")


def _valid_path(value):
    return type(value) is str and bool(value) and "\x00" not in value


def _valid_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


def _valid_market(value):
    return type(value) is str and value in _MARKETS


def _valid_period(value):
    if type(value) is not str:
        return False
    match = _PERIOD_RE.fullmatch(value)
    if match is None:
        return False
    return 1 <= int(match.group(1)) <= 9999 and 1 <= int(match.group(2)) <= 12


def _valid_observed_at(value):
    """Exact ASCII YYYY-MM-DDTHH:MM:SS.ffffffZ, real calendar day/time, no leap second."""
    if type(value) is not str:
        return False
    match = _OBSERVED_RE.fullmatch(value)
    if match is None:
        return False
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    if not 1 <= year <= 9999 or not 1 <= month <= 12:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    return 1 <= day <= days and hour <= 23 and minute <= 59 and second <= 59


# --------------------------------------------------------------------------
# Bounded reads and the pinned parser
# --------------------------------------------------------------------------


def _read_bounded(path, limit, stage):
    """Read one regular file (NOFOLLOW, NONBLOCK) up to ``limit`` bytes; always close the fd."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        raise BundleFailure(stage, "file_unreadable") from None
    code = None
    data = b""
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                code = "file_not_regular"
            elif info.st_size > limit:
                code = "file_too_large"
            else:
                chunks, total = [], 0
                while total <= limit:
                    chunk = os.read(fd, min(1 << 20, limit + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > limit:
                    code = "file_too_large"
                elif total == 0:
                    code = "file_empty"
                else:
                    data = b"".join(chunks)
        except OSError:
            code = "file_unreadable"
    finally:
        os.close(fd)
    if code is not None:
        raise BundleFailure(stage, code)
    return data


def _load_parser():
    """Read the pinned parser bytes once, hash them, compile THOSE bytes, exec as fresh module."""
    path = os.path.join(_PIN_DIR, PIN_NAME)
    raw = _read_bounded(path, PIN_MAX_BYTES, "dependencies")
    if _sha256(raw) != PARSER_SHA256:
        raise BundleFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType("revenue_json_pinned")
    module.__file__ = path
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        raise BundleFailure("dependencies", "dependency_load_failed") from None
    if not callable(getattr(module, "parse_response", None)) or not isinstance(
        getattr(module, "ParserFailure", None), type
    ):
        raise BundleFailure("dependencies", "dependency_load_failed")
    return module


def _run_parser(parser, raw, sha256, market, period):
    """Call parse_response exactly once.  Parser error text is never propagated."""
    try:
        result = parser.parse_response(raw, sha256, market, period)
    except parser.ParserFailure:
        raise BundleFailure("parse", "parse_rejected") from None
    if type(result) is not dict:
        raise BundleFailure("prepare", "unexpected_result")
    return result


def _rows(parsed):
    summary = parsed.get("summary")
    rows = summary.get("rows") if type(summary) is dict else None
    if type(rows) is not int or rows <= 0:
        raise BundleFailure("prepare", "unexpected_result")
    return rows


def _make_result(command, status, bundle_id, manifest, rows, written):
    return {
        "schema": RESULT_SCHEMA,
        "command": command,
        "status": status,
        "bundle_id": bundle_id,
        "raw_sha256": manifest["raw"]["sha256"],
        "parsed_sha256": manifest["parsed"]["sha256"],
        "market": manifest["market"],
        "expected_period": manifest["expected_period"],
        "observed_at": manifest["observed_at"],
        "observation_basis": OBSERVATION_BASIS,
        "rows": rows,
        "claims": _claims(),
        "output_reserved": written,
        "manifest_may_exist": written,
    }


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------


def _write_file(dir_fd, name, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while len(view):
            written = os.write(fd, view)
            if type(written) is not int or written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(output, raw, parsed_bytes, manifest_bytes, ctx):
    """Reserve ``output`` and write the three files.  Never deletes or retries anything."""
    try:
        os.mkdir(output, 0o700)
    except FileExistsError:
        raise BundleFailure("output", "output_exists") from None
    except (FileNotFoundError, NotADirectoryError):
        raise BundleFailure("output", "output_parent_missing") from None
    except (OSError, ValueError):
        raise BundleFailure("output", "output_failed") from None
    ctx.reserved = True
    dir_fd = -1
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        dir_fd = os.open(output, flags)
        _write_file(dir_fd, RAW_NAME, raw)
        _write_file(dir_fd, PARSED_NAME, parsed_bytes)
        _write_file(dir_fd, PENDING_NAME, manifest_bytes)
        ctx.manifest = True  # conservative: set before the link attempt
        os.link(PENDING_NAME, MANIFEST_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd,
                follow_symlinks=False)
        os.unlink(PENDING_NAME, dir_fd=dir_fd)
        os.fsync(dir_fd)
    except (OSError, NotImplementedError):
        raise BundleFailure("output", "output_failed") from None
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


def _build(input_path, expected_sha256, market, expected_period, observed_at, output_dir, ctx):
    if not (_valid_path(input_path) and _valid_hex64(expected_sha256)
            and _valid_market(market) and _valid_period(expected_period)
            and _valid_observed_at(observed_at) and _valid_path(output_dir)):
        raise _bad_arg()

    parser = _load_parser()
    raw = _read_bounded(input_path, RAW_MAX_BYTES, "input")
    if _sha256(raw) != expected_sha256:
        raise BundleFailure("hash", "hash_mismatch")
    parsed = _run_parser(parser, raw, expected_sha256, market, expected_period)
    parsed_bytes = _canonical(parsed)
    if len(parsed_bytes) > PARSED_MAX_BYTES:
        raise BundleFailure("prepare", "parsed_too_large")
    rows = _rows(parsed)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "mode": MODE,
        "market": market,
        "expected_period": expected_period,
        "observed_at": observed_at,
        "observation_basis": OBSERVATION_BASIS,
        "parser_sha256": PARSER_SHA256,
        "parser_profile": PARSER_PROFILE,
        "raw": {"path": RAW_NAME, "sha256": _sha256(raw), "bytes": len(raw)},
        "parsed": {"path": PARSED_NAME, "sha256": _sha256(parsed_bytes),
                   "bytes": len(parsed_bytes)},
        "semantic_evidence_ref": None,
        "claims": _claims(),
    }
    manifest_bytes = _canonical(manifest)
    if len(manifest_bytes) > MANIFEST_MAX_BYTES:
        raise BundleFailure("prepare", "manifest_too_large")
    result = _make_result("build", "created", _sha256(manifest_bytes), manifest, rows, True)
    _publish(output_dir, raw, parsed_bytes, manifest_bytes, ctx)
    return result


def _attach_flags(exc, reserved, manifest):
    try:
        exc.output_reserved = bool(reserved)
        exc.manifest_may_exist = bool(manifest)
    except Exception:
        pass


def build_bundle(input_path, expected_sha256, market, expected_period, observed_at, output_dir):
    """Build a new bundle directory; return a result dict or raise (flags attached)."""
    ctx = _Ctx()
    try:
        return _build(input_path, expected_sha256, market, expected_period, observed_at,
                      output_dir, ctx)
    except BaseException as exc:
        _attach_flags(exc, ctx.reserved, ctx.manifest)
        raise


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _Reject()
        out[key] = value
    return out


def _reject_token(_token):
    raise _Reject()


def _parse_int(token):
    if len(token) > 12:
        raise _Reject()
    return int(token)


def _strict_loads(text):
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_float=_reject_token,
                          parse_constant=_reject_token, parse_int=_parse_int)
    except (ValueError, RecursionError):
        raise BundleFailure("manifest", "json_invalid") from None


def _schema_invalid():
    return BundleFailure("manifest", "schema_invalid")


def _check_member(item, name, cap):
    if type(item) is not dict or set(item) != _MEMBER_KEYS:
        raise _schema_invalid()
    if type(item["path"]) is not str or item["path"] != name:
        raise _schema_invalid()
    if not _valid_hex64(item["sha256"]):
        raise _schema_invalid()
    size = item["bytes"]
    if type(size) is not int or not 0 < size <= cap:
        raise _schema_invalid()


def _validate_manifest(doc):
    if type(doc) is not dict or set(doc) != _MANIFEST_KEYS:
        raise _schema_invalid()
    for key, expected in (("schema", MANIFEST_SCHEMA), ("mode", MODE),
                          ("observation_basis", OBSERVATION_BASIS),
                          ("parser_sha256", PARSER_SHA256),
                          ("parser_profile", PARSER_PROFILE)):
        if type(doc[key]) is not str or doc[key] != expected:
            raise _schema_invalid()
    if not _valid_market(doc["market"]) or not _valid_period(doc["expected_period"]):
        raise _schema_invalid()
    if not _valid_observed_at(doc["observed_at"]):
        raise _schema_invalid()
    _check_member(doc["raw"], RAW_NAME, RAW_MAX_BYTES)
    _check_member(doc["parsed"], PARSED_NAME, PARSED_MAX_BYTES)
    if doc["semantic_evidence_ref"] is not None:
        raise _schema_invalid()
    claims = doc["claims"]
    if type(claims) is not dict or set(claims) != set(_CLAIM_KEYS):
        raise _schema_invalid()
    for key in _CLAIM_KEYS:
        if claims[key] is not False:
            raise _schema_invalid()


def _audit(manifest_path, expected_manifest_sha256):
    if not _valid_path(manifest_path) or os.path.basename(manifest_path) != MANIFEST_NAME:
        raise _bad_arg()
    if not _valid_hex64(expected_manifest_sha256):
        raise _bad_arg()

    manifest_raw = _read_bounded(manifest_path, MANIFEST_MAX_BYTES, "manifest")
    manifest_sha256 = _sha256(manifest_raw)
    if manifest_sha256 != expected_manifest_sha256:  # before any decoding or parsing
        raise BundleFailure("manifest", "hash_mismatch")
    if manifest_raw.startswith(b"\xef\xbb\xbf"):
        raise BundleFailure("manifest", "bom_present")
    try:
        text = manifest_raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise BundleFailure("manifest", "utf8_invalid") from None
    doc = _strict_loads(text)
    _validate_manifest(doc)
    if _canonical(doc) != manifest_raw:
        raise BundleFailure("manifest", "not_canonical")

    parser = _load_parser()

    base = os.path.dirname(manifest_path) or "."
    try:
        entries = sorted(os.listdir(base))
    except (OSError, ValueError):
        raise BundleFailure("bundle", "file_unreadable") from None
    if entries != sorted((RAW_NAME, PARSED_NAME, MANIFEST_NAME)):
        raise BundleFailure("bundle", "bundle_entries_invalid")

    raw = _read_bounded(os.path.join(base, RAW_NAME), RAW_MAX_BYTES, "bundle")
    saved = _read_bounded(os.path.join(base, PARSED_NAME), PARSED_MAX_BYTES, "bundle")
    if _sha256(raw) != doc["raw"]["sha256"] or len(raw) != doc["raw"]["bytes"]:
        raise BundleFailure("bundle", "raw_mismatch")
    if _sha256(saved) != doc["parsed"]["sha256"] or len(saved) != doc["parsed"]["bytes"]:
        raise BundleFailure("bundle", "parsed_mismatch")

    parsed = _run_parser(parser, raw, doc["raw"]["sha256"], doc["market"],
                         doc["expected_period"])
    if _canonical(parsed) != saved:
        raise BundleFailure("bundle", "parsed_mismatch")
    return _make_result("audit", "verified", manifest_sha256, doc, _rows(parsed), False)


def audit_bundle(manifest_path, expected_manifest_sha256):
    """Read-only audit of one bundle; return a result dict or raise.  Never writes."""
    try:
        return _audit(manifest_path, expected_manifest_sha256)
    except BaseException as exc:
        _attach_flags(exc, False, False)
        raise


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parse_args(args):
    """Return None for help, else (command, values in option order).  Never echoes input."""
    if args == ["--help"]:
        return None
    if not args or args[0] not in _COMMANDS:
        raise _bad_arg()
    command = args[0]
    options = _COMMANDS[command]
    if len(args) != 1 + 2 * len(options):
        raise _bad_arg()
    values = {}
    for i in range(1, len(args), 2):
        option = args[i]
        if option not in options or option in values:
            raise _bad_arg()
        values[option] = args[i + 1]
    return command, tuple(values[option] for option in options)


def _classify(exc):
    if isinstance(exc, KeyboardInterrupt):
        return "internal", "interrupted", EXIT_INTERRUPTED
    if isinstance(exc, BundleFailure):
        stage, code = getattr(exc, "stage", None), getattr(exc, "code", None)
        exit_code = getattr(exc, "exit_code", None)
        if (type(stage) is str and stage in STAGES and type(code) is str
                and code in _EXIT_BY_CODE and type(exit_code) is int
                and exit_code == _EXIT_BY_CODE[code]):
            return stage, code, exit_code
    return "internal", "unexpected", EXIT_OUTPUT


def _report(command, exc, flags):
    stage, code, exit_code = _classify(exc)
    reserved = flags[0] or getattr(exc, "output_reserved", False) is True
    manifest = flags[1] or getattr(exc, "manifest_may_exist", False) is True
    obj = {
        "schema": ERROR_SCHEMA,
        "command": command,
        "status": "error",
        "stage": stage,
        "code": code,
        "output_reserved": bool(reserved),
        "manifest_may_exist": bool(manifest),
    }
    try:
        sys.stderr.write(json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass  # the exit status still reports the failure
    return exit_code


def main(argv=None):
    command = None
    flags = (False, False)
    try:
        if argv is None:
            args = list(sys.argv[1:])
        elif type(argv) in (list, tuple):
            args = list(argv)
        else:
            raise _bad_arg()
        if any(type(item) is not str for item in args):
            raise _bad_arg()
        if args and args[0] in _COMMANDS:
            command = args[0]
        parsed = _parse_args(args)
        if parsed is None:
            try:
                sys.stdout.write(HELP_TEXT)
                sys.stdout.flush()
            except (OSError, ValueError):
                raise BundleFailure("output", "output_failed") from None
            return 0
        command, values = parsed
        result = (build_bundle if command == "build" else audit_bundle)(*values)
        flags = (result["output_reserved"] is True, result["manifest_may_exist"] is True)
        line = json.dumps(result, ensure_ascii=True, allow_nan=False, sort_keys=True,
                          separators=(",", ":")) + "\n"
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            raise BundleFailure("output", "output_failed") from None
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        return _report(command, exc, flags)


if __name__ == "__main__":
    raise SystemExit(main())
