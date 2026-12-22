#!/usr/bin/env python3
"""Strict read-only audit of an existing five-file quote bundle and its provenance sidecar.

    python provenance_audit.py audit --manifest PATH --expected-manifest-sha256 HEX \
        --expected-provenance-sha256 HEX --require-mode archived-replay|http-capture
    python provenance_audit.py --help

This is an internal-consistency check only.  It does not prove data authenticity,
historical availability, a trusted timestamp or a signature, and it does not bind
a later, separate apply step to the files it inspected.

No output files, network, database, apply/init, retries, environment variables
or .env.  Standard library plus the hash-pinned ``quote_bundle.py`` (which in turn
loads the hash-pinned ``offline_ingest.py`` and its four pinned dependencies).

Exit codes: 0 ok, 2 input/dependency/consistency, 4 unexpected, 130 interrupted.
Error JSON (stderr) contains fixed labels only: never values, paths, environment
values, exception text or tracebacks.
"""

import collections
import hashlib
import json
import os
import re
import stat
import sys
import types

__all__ = ["audit_bundle", "verify_bundle", "VerifiedBundle", "main", "AuditFailure"]

RESULT_SCHEMA = "quote-provenance-audit/1"
ERROR_SCHEMA = "quote-provenance-audit-error/1"

BUNDLE_NAME = "quote_bundle.py"
BUNDLE_SHA256 = "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d"
BUNDLE_MAX_BYTES = 256 * 1024
PROVENANCE_MAX_BYTES = 64 * 1024
# Directory holding the pinned quote_bundle.py, offline_ingest.py and dependencies/.
# Fixed at import time; tests may point it at a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

MANIFEST_NAME = "manifest.json"
PROVENANCE_NAME = "provenance.json"

MODE_REPLAY = "archived-replay"
MODE_CAPTURE = "http-capture"
MODES = (MODE_REPLAY, MODE_CAPTURE)

REPLAY_SCHEMA = "quote-bundle-provenance/1"
REPLAY_BASIS = "caller-declared-replay-time"
CAPTURE_SCHEMA = "quote-capture-provenance/1"
CAPTURE_BASIS = "local-receive-clock"

EXIT_INPUT, EXIT_UNEXPECTED, EXIT_INTERRUPTED = 2, 4, 130

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_ELAPSED_NS = 60_000_000_000
CAPTURE_MIN_YEAR = 2009
ALLOWED_CONTENT_TYPES = frozenset(
    ("text/csv", "application/csv", "text/plain", "application/octet-stream")
)

_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_OPTIONS = (
    "--manifest",
    "--expected-manifest-sha256",
    "--expected-provenance-sha256",
    "--require-mode",
)
_CLAIM_KEYS = frozenset(
    ("historical_availability_verified", "source_authenticity_verified", "production_deployed")
)
_REPLAY_KEYS = frozenset(
    ("schema", "mode", "recorded_at", "observation_basis", "original_observed_at",
     "request_sha256", "manifest_sha256", "claims")
)
_CAPTURE_KEYS = frozenset(
    ("schema", "mode", "observation_basis", "original_published_at", "request_sha256",
     "manifest_sha256", "markets", "claims")
)
_MARKET_KEYS = frozenset(
    ("profile", "url", "started_at", "completed_at", "elapsed_ns", "status",
     "content_type", "body_sha256", "body_bytes")
)
_MARKETS = ("twse", "tpex")
_PROFILES = {"twse": "twse-csv-mi-index/1", "tpex": "tpex-csv-daily-quotes/1"}
_URL_PREFIX = {
    "twse": "https://www.twse.com.tw/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date=",
    "tpex": "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date=",
}

STAGES = frozenset(
    ("arguments", "dependencies", "manifest", "provenance", "universe", "twse", "tpex",
     "decode", "parse", "prepare", "output", "internal")
)
CODES = frozenset(
    ("usage_error", "hash_format_invalid", "file_unreadable", "file_not_regular",
     "file_too_large", "hash_mismatch", "json_invalid", "schema_invalid",
     "universe_invalid", "dependency_hash_mismatch", "dependency_load_failed",
     "utf8_invalid", "archive_rejected", "text_hash_mismatch", "parse_rejected",
     "report_mismatch", "no_selected_rows", "prepare_rejected", "unexpected_result",
     "mode_mismatch", "provenance_mismatch", "output_failed", "unexpected", "interrupted")
    + tuple("parse_" + c for c in (
        "input", "limit", "format", "header", "date",
        "row", "numeric", "duplicate", "truncated", "footer"))
    + tuple("archive_" + c for c in (
        "type", "size", "base64", "protocol", "frame",
        "opcode", "length", "memo", "terminator", "utf8"))
)

HELP_TEXT = (
    "usage: provenance_audit.py audit --manifest PATH --expected-manifest-sha256 HEX "
    "--expected-provenance-sha256 HEX --require-mode archived-replay|http-capture\n"
    "Read-only internal-consistency audit of a five-file quote bundle and its provenance.\n"
    "Not a proof of authenticity or a signature check. No network, database, "
    "environment or .env access; no files are written.\n"
)


class AuditFailure(Exception):
    """Handled failure carrying only fixed labels."""

    def __init__(self, stage, code, exit_code=EXIT_INPUT):
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.exit_code = exit_code


class _Ctx:
    """Progress record.  ``stage`` is read by the pinned entry's prepare_inputs."""

    def __init__(self):
        self.command = None
        self.stage = "arguments"
        self.bundle = None
        self.entry = None


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _claims():
    return {key: False for key in sorted(_CLAIM_KEYS)}


def _is_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


# --------------------------------------------------------------------------
# Pinned quote_bundle.py (tiny bootstrap reader; everything else is pinned code)
# --------------------------------------------------------------------------


def _read_bundle_bytes(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        raise AuditFailure("dependencies", "file_unreadable") from None
    code = None
    data = b""
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                code = "file_not_regular"
            elif info.st_size > BUNDLE_MAX_BYTES:
                code = "file_too_large"
            else:
                chunks, total = [], 0
                while total <= BUNDLE_MAX_BYTES:
                    chunk = os.read(fd, min(1 << 20, BUNDLE_MAX_BYTES + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > BUNDLE_MAX_BYTES:
                    code = "file_too_large"
                else:
                    data = b"".join(chunks)
        except OSError:
            code = "file_unreadable"
    finally:
        os.close(fd)
    if code is not None:
        raise AuditFailure("dependencies", code)
    return data


def _load_pinned_bundle():
    """Verify and execute the pinned quote_bundle.py bytes as a fresh module."""
    path = os.path.join(SCRIPT_DIR, BUNDLE_NAME)
    raw = _read_bundle_bytes(path)
    if _sha256(raw) != BUNDLE_SHA256:
        raise AuditFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType("quote_bundle_pinned_for_provenance_audit")
    module.__file__ = path
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        raise AuditFailure("dependencies", "dependency_load_failed") from None
    if not callable(getattr(module, "load_entry", None)) or not callable(
        getattr(module, "_load_inputs", None)
    ):
        raise AuditFailure("dependencies", "dependency_load_failed")
    return module


# --------------------------------------------------------------------------
# Small wrappers that relabel the pinned entry's stage (it has no "provenance")
# --------------------------------------------------------------------------


def _read(entry, path, limit, label):
    try:
        return entry.read_bounded_file(path, limit, "manifest")
    except entry.CliFailure as exc:
        raise AuditFailure(label, exc.code, exc.exit_code) from None


def _decode_json(entry, raw, label):
    try:
        return entry.strict_json_loads(raw, "manifest")
    except entry.CliFailure as exc:
        raise AuditFailure(label, exc.code, exc.exit_code) from None


# --------------------------------------------------------------------------
# Provenance validation (before prepare_inputs)
# --------------------------------------------------------------------------


def _bad(code="schema_invalid"):
    return AuditFailure("provenance", code, EXIT_INPUT)


def _ts(entry, value):
    """Strict 6-digit UTC ``Z`` timestamp via the pinned validator, else None."""
    return entry._parse_observed_at(value)


def _is_int(value):
    return type(value) is int


def _check_common(doc, manifest_sha256):
    claims = doc["claims"]
    if type(claims) is not dict or set(claims) != _CLAIM_KEYS:
        raise _bad()
    for key in _CLAIM_KEYS:
        if claims[key] is not False:
            raise _bad()
    if not _is_hex64(doc["request_sha256"]) or not _is_hex64(doc["manifest_sha256"]):
        raise _bad()
    if doc["manifest_sha256"] != manifest_sha256:
        raise _bad("provenance_mismatch")


def _check_replay(entry, doc, manifest_observed_text, manifest_sha256):
    if type(doc["schema"]) is not str or doc["schema"] != REPLAY_SCHEMA:
        raise _bad()
    if type(doc["observation_basis"]) is not str or doc["observation_basis"] != REPLAY_BASIS:
        raise _bad()
    if doc["original_observed_at"] is not None:
        raise _bad()
    _check_common(doc, manifest_sha256)
    if _ts(entry, doc["recorded_at"]) is None:
        raise _bad()
    if doc["recorded_at"] != manifest_observed_text:
        raise _bad("provenance_mismatch")


def _market_shape(entry, market, item):
    if type(item) is not dict or set(item) != _MARKET_KEYS:
        raise _bad()
    for key in ("profile", "url", "content_type"):
        if type(item[key]) is not str:
            raise _bad()
    started = _ts(entry, item["started_at"])
    completed = _ts(entry, item["completed_at"])
    if started is None or completed is None:
        raise _bad()
    elapsed = item["elapsed_ns"]
    if not _is_int(elapsed) or not 0 <= elapsed <= MAX_ELAPSED_NS:
        raise _bad()
    if not _is_int(item["status"]):
        raise _bad()
    if not _is_hex64(item["body_sha256"]):
        raise _bad()
    size = item["body_bytes"]
    if not _is_int(size) or not 0 < size <= MAX_BODY_BYTES:
        raise _bad()
    return started, completed


def _expected_url(market, source_date):
    if market == "twse":
        stamp = "%04d%02d%02d" % (source_date.year, source_date.month, source_date.day)
    else:
        stamp = "%04d/%02d/%02d" % (source_date.year, source_date.month, source_date.day)
    return _URL_PREFIX[market] + stamp


def _check_capture(entry, doc, spec, inputs, manifest_observed_text, manifest_sha256):
    if type(doc["schema"]) is not str or doc["schema"] != CAPTURE_SCHEMA:
        raise _bad()
    if type(doc["observation_basis"]) is not str or doc["observation_basis"] != CAPTURE_BASIS:
        raise _bad()
    if doc["original_published_at"] is not None:
        raise _bad()
    _check_common(doc, manifest_sha256)
    markets = doc["markets"]
    if type(markets) is not dict or set(markets) != set(_MARKETS):
        raise _bad()
    times = {}
    for market in _MARKETS:
        times[market] = _market_shape(entry, market, markets[market])

    # Shape is fully valid; now the relations to the manifest and the verified bytes.
    source_date = spec["source_date"]
    if source_date.year < CAPTURE_MIN_YEAR:
        raise _bad("provenance_mismatch")
    for market in _MARKETS:
        item = markets[market]
        entry_spec = spec["markets"][market]
        data = inputs.markets[market].data
        if entry_spec["encoding"] != entry.ENCODING_UTF8:
            raise _bad("provenance_mismatch")
        if item["profile"] != _PROFILES[market]:
            raise _bad("provenance_mismatch")
        if item["url"] != _expected_url(market, source_date):
            raise _bad("provenance_mismatch")
        if item["status"] != 200:
            raise _bad("provenance_mismatch")
        if item["content_type"] not in ALLOWED_CONTENT_TYPES:
            raise _bad("provenance_mismatch")
        if item["body_sha256"] != entry_spec["sha256"] or item["body_sha256"] != _sha256(data):
            raise _bad("provenance_mismatch")
        if item["body_bytes"] != len(data):
            raise _bad("provenance_mismatch")

    # Wall-clock order only; elapsed_ns (monotonic) is deliberately independent.
    twse_start, twse_done = times["twse"]
    tpex_start, tpex_done = times["tpex"]
    if not (twse_start <= twse_done <= tpex_start <= tpex_done):
        raise _bad("provenance_mismatch")
    if markets["tpex"]["completed_at"] != manifest_observed_text or (
        spec["observed_at"] != tpex_done
    ):
        raise _bad("provenance_mismatch")


def _validate_provenance(entry, doc, required_mode, spec, inputs, manifest_doc, manifest_sha256):
    if type(doc) is not dict:
        raise _bad()
    mode = doc.get("mode")
    if type(mode) is not str or mode not in MODES:
        raise _bad()
    if mode != required_mode:
        raise _bad("mode_mismatch")
    manifest_observed_text = manifest_doc["event"]["observed_at"]
    if mode == MODE_REPLAY:
        if set(doc) != _REPLAY_KEYS:
            raise _bad()
        _check_replay(entry, doc, manifest_observed_text, manifest_sha256)
    else:
        if set(doc) != _CAPTURE_KEYS:
            raise _bad()
        _check_capture(entry, doc, spec, inputs, manifest_observed_text, manifest_sha256)


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def _validate_arguments(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                        required_mode):
    if (
        type(manifest_path) is not str
        or not manifest_path
        or "\x00" in manifest_path
        or os.path.basename(manifest_path) != MANIFEST_NAME
    ):
        raise AuditFailure("arguments", "usage_error")
    if type(required_mode) is not str or required_mode not in MODES:
        raise AuditFailure("arguments", "usage_error")
    if not _is_hex64(expected_manifest_sha256) or not _is_hex64(expected_provenance_sha256):
        raise AuditFailure("arguments", "hash_format_invalid")


VerifiedBundle = collections.namedtuple(
    "VerifiedBundle", "result entry dependencies inputs prepared")


def _verify(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
            required_mode, ctx):
    ctx.stage = "arguments"
    _validate_arguments(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                        required_mode)

    # Bootstrap every pinned module before touching any bundle input.
    ctx.stage = "dependencies"
    bundle = ctx.bundle = _load_pinned_bundle()
    entry = ctx.entry = bundle.load_entry()
    deps = entry.load_pinned_dependencies()

    # Read both raw files, then compare BOTH hashes, before decoding any JSON.
    ctx.stage = "manifest"
    manifest_raw = _read(entry, manifest_path, entry.MANIFEST_MAX_BYTES, "manifest")
    ctx.stage = "provenance"
    provenance_path = os.path.join(os.path.dirname(manifest_path), PROVENANCE_NAME)
    provenance_raw = _read(entry, provenance_path, PROVENANCE_MAX_BYTES, "provenance")
    manifest_sha256 = _sha256(manifest_raw)
    provenance_sha256 = _sha256(provenance_raw)
    if manifest_sha256 != expected_manifest_sha256:
        raise AuditFailure("manifest", "hash_mismatch")
    if provenance_sha256 != expected_provenance_sha256:
        raise AuditFailure("provenance", "hash_mismatch")

    # Verified manifest bytes -> spec; companion files read and hashed once (pinned
    # helper, same Inputs construction as the entry); all raw hashes precede decoding.
    ctx.stage = "manifest"
    manifest_doc = entry.strict_json_loads(manifest_raw, "manifest")
    spec = entry.validate_manifest(manifest_doc)
    inputs, _universe_raw = bundle._load_inputs(entry, manifest_path, spec, manifest_sha256, ctx)

    ctx.stage = "provenance"
    provenance = _decode_json(entry, provenance_raw, "provenance")
    _validate_provenance(entry, provenance, required_mode, spec, inputs, manifest_doc,
                         manifest_sha256)

    ctx.stage = "prepare"
    prep = entry.prepare_inputs(inputs, deps, ctx)

    result = {
        "schema": RESULT_SCHEMA,
        "command": "audit",
        "status": "verified",
        "mode": required_mode,
        "observation_basis": provenance["observation_basis"],
        "manifest_sha256": manifest_sha256,
        "provenance_sha256": provenance_sha256,
        "request_sha256": provenance["request_sha256"],
        "request_bytes_verified": False,
        "provenance_consistency_verified": True,
        "database_write_enforced": False,
        "prepared": prep.prepared,
        "parser_report": prep.report,
        "claims": _claims(),
    }
    return VerifiedBundle(result=result, entry=entry, dependencies=deps, inputs=inputs,
                          prepared=prep)


def verify_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                  required_mode, ctx=None):
    """Verify one bundle; return a ``VerifiedBundle`` or raise a fixed-label failure.

    Trusted in-process API for a future same-process consumer.  ``prepared`` is the
    pinned entry's ``Prepared`` (event, rows, report, prepared) built from the bytes
    read once during this call; a consumer must use it directly and not reread the
    files.  Nested payloads are plain mutable objects: this is not a security
    capability and nothing here enforces a later database write.  Never writes.
    """
    ctx = _Ctx() if ctx is None else ctx
    return _verify(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                   required_mode, ctx)


def audit_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                 required_mode, ctx=None):
    """Audit one bundle; return the result dict or raise a fixed-label failure.

    Never writes anything.  Raised exceptions carry ``stage``, ``code`` and
    ``exit_code`` attributes only.
    """
    return verify_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                         required_mode, ctx).result


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parse_args(args):
    """Return None for help, else (manifest, manifest_sha, provenance_sha, mode)."""
    if args == ["--help"]:
        return None
    usage = AuditFailure("arguments", "usage_error")
    if len(args) != 9 or type(args[0]) is not str or args[0] != "audit":
        raise usage
    values = {}
    for i in range(1, 9, 2):
        option, value = args[i], args[i + 1]
        if type(option) is not str or option not in _OPTIONS or option in values:
            raise usage
        if type(value) is not str:
            raise usage
        values[option] = value
    return (values["--manifest"], values["--expected-manifest-sha256"],
            values["--expected-provenance-sha256"], values["--require-mode"])


def _classify(exc, ctx):
    if isinstance(exc, KeyboardInterrupt):
        stage, code, exit_code = ctx.stage, "interrupted", EXIT_INTERRUPTED
    elif isinstance(exc, AuditFailure) or (
        ctx.bundle is not None and isinstance(exc, getattr(ctx.bundle, "BundleFailure", ()))
    ) or (
        ctx.entry is not None and isinstance(exc, getattr(ctx.entry, "CliFailure", ()))
    ):
        stage = getattr(exc, "stage", None)
        code = getattr(exc, "code", None)
        exit_code = getattr(exc, "exit_code", None)
    else:
        stage, code, exit_code = ctx.stage, "unexpected", EXIT_UNEXPECTED
    if type(stage) is not str or stage not in STAGES:
        stage = "internal"
    if type(code) is not str or code not in CODES:
        code = "unexpected"
    if exit_code not in (EXIT_INPUT, EXIT_UNEXPECTED, EXIT_INTERRUPTED):
        exit_code = EXIT_UNEXPECTED
    return stage, code, exit_code


def _report(ctx, stage, code, exit_code):
    obj = {
        "schema": ERROR_SCHEMA,
        "command": ctx.command,
        "status": "error",
        "stage": stage,
        "code": code,
    }
    try:
        sys.stderr.write(json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass  # the exit status still reports the failure
    return exit_code


def main(argv=None):
    ctx = _Ctx()
    try:
        args = sys.argv[1:] if argv is None else list(argv)
        if args and type(args[0]) is str and args[0] == "audit":
            ctx.command = "audit"
        parsed = _parse_args(args)
        if parsed is None:
            try:
                sys.stdout.write(HELP_TEXT)
                sys.stdout.flush()
            except (OSError, ValueError):
                return EXIT_UNEXPECTED
            return 0
        result = audit_bundle(*parsed, ctx=ctx)
        ctx.stage = "output"
        try:
            line = json.dumps(result, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")) + "\n"
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError, TypeError):
            raise AuditFailure("output", "output_failed", EXIT_UNEXPECTED) from None
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        return _report(ctx, *_classify(exc, ctx))


if __name__ == "__main__":
    raise SystemExit(main())
