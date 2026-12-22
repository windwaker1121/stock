#!/usr/bin/env python3
"""Strict read-only audit of a completed seven-file v2 capture bundle.

    python provenance_audit_v2.py audit --manifest PATH --expected-manifest-sha256 HEX \
        --expected-provenance-sha256 HEX --require-mode http-capture
    python provenance_audit_v2.py --help

Offline, v2-only: no HTTP, environment, database, file writes, parser rewrite or
automatic v1 fallback.  Only ``--require-mode http-capture`` and provenance schema
``quote-capture-provenance/2`` are accepted; archived-replay and v1 bundles are
rejected.  The v1 auditor is neither imported nor patched.

This is an internal-consistency check.  It proves neither authenticity, historical
availability, a trusted timestamp nor the original request bytes (which are absent
from the bundle; ``request_sha256`` is format-checked only).  The expected hashes
are supplied by the caller and are not a trust root.

Pinned modules (each read bounded, regular file, no symlink, hashed and compiled
BEFORE execution; never imported by name; ``sys.modules`` ignored):
  * ``quote_bundle.py``  -> ``load_entry``, ``BundleFailure`` (it pins the entry
    ``offline_ingest.py`` and, through it, the four dependencies).
  * the entry: ``read_bounded_file``, ``strict_json_loads``, ``validate_manifest``,
    ``parse_universe_bytes``, ``prepare_inputs``, ``load_pinned_dependencies``,
    ``_parse_observed_at`` (private), ``Inputs``, ``MarketInput``, ``CliFailure``,
    ``UNIVERSE_*``/``ENCODING_UTF8``.
  * ``wire_encoding.py``: ONLY ``parse_content_type``, ``normalize_body``,
    ``WireEncodingError`` (and ``PROFILE``).
``capture_v2_reference.py`` is a schema reference only and is never loaded.

Exit codes: 0 ok, 2 input/pin/provenance/codec, 4 unexpected/output, 130 interrupted.
Error JSON (stderr) holds fixed labels only.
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

RESULT_SCHEMA = "quote-provenance-audit/2"
ERROR_SCHEMA = "quote-provenance-audit-error/2"

BUNDLE_NAME = "quote_bundle.py"
BUNDLE_SHA256 = "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d"
WIRE_NAME = "wire_encoding.py"
WIRE_SHA256 = "0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5"
WIRE_PROFILE = "quote-wire-codec/1"
PIN_MAX_BYTES = 256 * 1024
# Directory holding the pinned files.  Fixed at import time; tests may point it at a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

MANIFEST_NAME = "manifest.json"
PROVENANCE_NAME = "provenance.json"
UNIVERSE_NAME = "universe.json"

MODE_CAPTURE = "http-capture"
CAPTURE_SCHEMA = "quote-capture-provenance/2"
CAPTURE_BASIS = "local-receive-clock"

EXIT_INPUT, EXIT_UNEXPECTED, EXIT_INTERRUPTED = 2, 4, 130

METADATA_MAX_BYTES = 64 * 1024
UNIVERSE_MAX_BYTES = 256 * 1024
WIRE_MAX_BYTES = 8 * 1024 * 1024
TEXT_MAX_BYTES = 8 * 1024 * 1024
MAX_ELAPSED_NS = 60_000_000_000
MIN_YEAR = 2009  # source_date >= 2009-01-01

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
_TOP_KEYS = frozenset(
    ("schema", "mode", "observation_basis", "request_sha256", "manifest_sha256",
     "original_published_at", "markets", "claims")
)
_RECORD_KEYS = frozenset(
    ("profile", "url", "started_at", "completed_at", "elapsed_ns", "status",
     "content_type_header", "content_type", "charset", "codec", "wire_path", "wire_sha256",
     "wire_bytes", "text_path", "text_sha256", "text_bytes")
)
_MARKETS = ("twse", "tpex")
_PROFILES = {"twse": "twse-csv-mi-index/2", "tpex": "tpex-csv-daily-quotes/2"}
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
     "mode_mismatch", "provenance_mismatch", "output_failed", "unexpected", "interrupted",
     # v2 additions
     "decode_failed", "utf8_too_large", "wire_text_mismatch")
    + tuple("parse_" + c for c in (
        "input", "limit", "format", "header", "date",
        "row", "numeric", "duplicate", "truncated", "footer"))
    + tuple("archive_" + c for c in (
        "type", "size", "base64", "protocol", "frame",
        "opcode", "length", "memo", "terminator", "utf8"))
)

HELP_TEXT = (
    "usage: provenance_audit_v2.py audit --manifest PATH --expected-manifest-sha256 HEX "
    "--expected-provenance-sha256 HEX --require-mode http-capture\n"
    "Read-only internal-consistency audit of a seven-file v2 capture bundle.\n"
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
    """Progress record.  ``stage`` is written by the pinned entry's prepare_inputs."""

    def __init__(self):
        self.command = None
        self.stage = "arguments"
        self.bundle = None
        self.entry = None
        self.codec = None


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _claims():
    return {key: False for key in sorted(_CLAIM_KEYS)}


def _is_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


def _is_int(value):
    return type(value) is int


# --------------------------------------------------------------------------
# Pinned modules (tiny bootstrap reader; everything else is pinned code)
# --------------------------------------------------------------------------


def _read_pinned_bytes(path):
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
            elif info.st_size > PIN_MAX_BYTES:
                code = "file_too_large"
            else:
                chunks, total = [], 0
                while total <= PIN_MAX_BYTES:
                    chunk = os.read(fd, min(1 << 20, PIN_MAX_BYTES + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > PIN_MAX_BYTES:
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


def _load_pinned(name, expected_sha256, module_name):
    """Read, hash-check, compile and only then execute one pinned file (fresh module)."""
    path = os.path.join(SCRIPT_DIR, name)
    raw = _read_pinned_bytes(path)
    if _sha256(raw) != expected_sha256:
        raise AuditFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType(module_name)
    module.__file__ = path
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        raise AuditFailure("dependencies", "dependency_load_failed") from None
    return module


def _load_bundle():
    """Verify and execute the pinned quote_bundle.py as a fresh module (every call)."""
    module = _load_pinned(BUNDLE_NAME, BUNDLE_SHA256, "provenance_audit_v2_pinned_quote_bundle")
    if not callable(getattr(module, "load_entry", None)) or not isinstance(
        getattr(module, "BundleFailure", None), type
    ):
        raise AuditFailure("dependencies", "dependency_load_failed")
    return module


def _load_wire_codec():
    """Verify and execute the pinned shared wire codec as a fresh module (every call)."""
    module = _load_pinned(WIRE_NAME, WIRE_SHA256, "provenance_audit_v2_pinned_wire_encoding")
    ok = (getattr(module, "PROFILE", None) == WIRE_PROFILE
          and callable(getattr(module, "parse_content_type", None))
          and callable(getattr(module, "normalize_body", None))
          and isinstance(getattr(module, "WireEncodingError", None), type))
    if not ok:
        raise AuditFailure("dependencies", "dependency_load_failed")
    return module


# --------------------------------------------------------------------------
# Reads (all through the pinned entry; the entry has no "provenance" stage)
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
# Provenance validation (metadata only; before any companion file is read)
# --------------------------------------------------------------------------


def _bad(code="schema_invalid"):
    return AuditFailure("provenance", code, EXIT_INPUT)


def _expected_url(market, source_date):
    if market == "twse":
        stamp = "%04d%02d%02d" % (source_date.year, source_date.month, source_date.day)
    else:
        stamp = "%04d/%02d/%02d" % (source_date.year, source_date.month, source_date.day)
    return _URL_PREFIX[market] + stamp


def _record_shape(entry, codec, item):
    """Exact keys/types/ranges of one market record.  Returns (started, completed, parsed)."""
    if type(item) is not dict or set(item) != _RECORD_KEYS:
        raise _bad()
    for key in ("profile", "url", "content_type_header", "content_type", "codec",
                "wire_path", "text_path"):
        if type(item[key]) is not str:
            raise _bad()
    if item["charset"] is not None and type(item["charset"]) is not str:
        raise _bad()
    started = entry._parse_observed_at(item["started_at"])
    completed = entry._parse_observed_at(item["completed_at"])
    if started is None or completed is None:
        raise _bad()
    elapsed = item["elapsed_ns"]
    if not _is_int(elapsed) or not 0 <= elapsed <= MAX_ELAPSED_NS:
        raise _bad()
    if not _is_int(item["status"]):
        raise _bad()
    for key in ("wire_sha256", "text_sha256"):
        if not _is_hex64(item[key]):
            raise _bad()
    for key, cap in (("wire_bytes", WIRE_MAX_BYTES), ("text_bytes", TEXT_MAX_BYTES)):
        size = item[key]
        if not _is_int(size) or not 0 < size <= cap:
            raise _bad()
    # The recorded header must be accepted by the pinned codec; no null fallback.
    parsed = None
    try:
        parsed = codec.parse_content_type(item["content_type_header"])
    except codec.WireEncodingError:
        parsed = None
    if parsed is None or getattr(parsed, "header", None) != item["content_type_header"]:
        raise _bad()
    return started, completed, parsed


def _validate_provenance(entry, codec, doc, required_mode, spec, manifest_doc, manifest_sha256):
    """Validate everything knowable from the metadata.  Returns {market: record}."""
    if type(doc) is not dict:
        raise _bad()
    mode = doc.get("mode")
    if type(mode) is not str:
        raise _bad()
    if mode != required_mode:
        raise _bad("mode_mismatch")
    if set(doc) != _TOP_KEYS:
        raise _bad()
    if type(doc["schema"]) is not str or doc["schema"] != CAPTURE_SCHEMA:
        raise _bad()
    if type(doc["observation_basis"]) is not str or doc["observation_basis"] != CAPTURE_BASIS:
        raise _bad()
    if doc["original_published_at"] is not None:
        raise _bad()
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
    markets = doc["markets"]
    if type(markets) is not dict or set(markets) != set(_MARKETS):
        raise _bad()

    shaped = {}
    for market in _MARKETS:
        shaped[market] = _record_shape(entry, codec, markets[market])

    # Shapes are valid; now relations to the manifest and the fixed contract.
    source_date = spec["source_date"]
    for market in _MARKETS:
        item = markets[market]
        parsed = shaped[market][2]
        manifest_item = spec["markets"][market]
        if item["profile"] != _PROFILES[market]:
            raise _bad("provenance_mismatch")
        if item["url"] != _expected_url(market, source_date):
            raise _bad("provenance_mismatch")
        if item["status"] != 200:
            raise _bad("provenance_mismatch")
        if item["wire_path"] != market + ".http.bin" or item["text_path"] != market + ".txt":
            raise _bad("provenance_mismatch")
        if (item["content_type"] != parsed.mime or item["charset"] != parsed.charset
                or item["codec"] != parsed.codec):
            raise _bad("provenance_mismatch")
        if item["text_sha256"] != manifest_item["text_sha256"]:
            raise _bad("provenance_mismatch")

    # Wall-clock order only; elapsed_ns (monotonic) is deliberately independent.
    twse_start, twse_done = shaped["twse"][0], shaped["twse"][1]
    tpex_start, tpex_done = shaped["tpex"][0], shaped["tpex"][1]
    if not (twse_start <= twse_done <= tpex_start <= tpex_done):
        raise _bad("provenance_mismatch")
    if markets["tpex"]["completed_at"] != manifest_doc["event"]["observed_at"] or (
        spec["observed_at"] != tpex_done
    ):
        raise _bad("provenance_mismatch")
    return markets


# --------------------------------------------------------------------------
# Wire normalization (delegated to the pinned codec)
# --------------------------------------------------------------------------


def _wire_failure(exc):
    """Map a pinned-codec error to a fixed-label AuditFailure."""
    code = getattr(exc, "code", None)
    stage = getattr(exc, "stage", None)
    if code == "decode_failed":
        return AuditFailure("decode", "decode_failed", EXIT_INPUT)
    if code == "utf8_too_large":
        return AuditFailure("decode", "utf8_too_large", EXIT_INPUT)
    if stage == "header":
        return AuditFailure("provenance", "schema_invalid", EXIT_INPUT)
    return AuditFailure("decode", "unexpected_result", EXIT_UNEXPECTED)


def _normalize(codec, market, item, wire, text):
    """Call ``codec.normalize_body`` once and bind its result to the retained bytes."""
    failure = None
    decoded = None
    try:
        decoded = codec.normalize_body(wire, item["content_type_header"])
    except codec.WireEncodingError as exc:
        failure = _wire_failure(exc)
    if failure is not None:
        raise failure from None
    utf8 = getattr(decoded, "utf8", None)
    if type(utf8) is not bytes:
        raise AuditFailure("decode", "unexpected_result", EXIT_UNEXPECTED)
    # Byte equality with the retained text; a hash comparison alone is not enough.
    if utf8 != text:
        raise AuditFailure("decode", "wire_text_mismatch", EXIT_INPUT)
    ct = decoded.content_type
    ok = (
        type(decoded.wire_bytes) is int and decoded.wire_bytes == item["wire_bytes"]
        and type(decoded.utf8_bytes) is int and decoded.utf8_bytes == item["text_bytes"]
        and decoded.wire_sha256 == item["wire_sha256"]
        and decoded.utf8_sha256 == item["text_sha256"]
        and ct.header == item["content_type_header"]
        and ct.mime == item["content_type"]
        and ct.charset == item["charset"]
        and ct.codec == item["codec"]
    )
    if not ok:
        raise AuditFailure("decode", "unexpected_result", EXIT_UNEXPECTED)
    return decoded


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
    if type(required_mode) is not str or required_mode != MODE_CAPTURE:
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
    bundle = ctx.bundle = _load_bundle()
    codec = ctx.codec = _load_wire_codec()
    entry = ctx.entry = bundle.load_entry()
    deps = entry.load_pinned_dependencies()

    # Metadata first: read both, compare BOTH hashes, only then decode any JSON.
    base = os.path.dirname(manifest_path)
    ctx.stage = "manifest"
    manifest_raw = _read(entry, manifest_path, METADATA_MAX_BYTES, "manifest")
    ctx.stage = "provenance"
    provenance_raw = _read(entry, os.path.join(base, PROVENANCE_NAME), METADATA_MAX_BYTES,
                           "provenance")
    manifest_sha256 = _sha256(manifest_raw)
    provenance_sha256 = _sha256(provenance_raw)
    if manifest_sha256 != expected_manifest_sha256:
        raise AuditFailure("manifest", "hash_mismatch")
    if provenance_sha256 != expected_provenance_sha256:
        raise AuditFailure("provenance", "hash_mismatch")

    ctx.stage = "manifest"
    manifest_doc = _decode_json(entry, manifest_raw, "manifest")
    spec = entry.validate_manifest(manifest_doc)
    if spec["source_date"].year < MIN_YEAR:
        raise AuditFailure("manifest", "schema_invalid")
    for market in _MARKETS:
        if spec["markets"][market]["encoding"] != entry.ENCODING_UTF8:
            raise AuditFailure("manifest", "schema_invalid")

    ctx.stage = "provenance"
    provenance = _decode_json(entry, provenance_raw, "provenance")
    records = _validate_provenance(entry, codec, provenance, required_mode, spec, manifest_doc,
                                   manifest_sha256)

    # Each remaining raw file is read exactly once; nothing is decoded until all hashes pass.
    ctx.stage = "universe"
    universe_raw = _read(entry, os.path.join(base, UNIVERSE_NAME), UNIVERSE_MAX_BYTES,
                         "universe")
    wires, texts = {}, {}
    for market in _MARKETS:
        ctx.stage = market
        wires[market] = _read(entry, os.path.join(base, market + ".http.bin"),
                              WIRE_MAX_BYTES, market)
    for market in _MARKETS:
        ctx.stage = market
        texts[market] = _read(entry, os.path.join(base, market + ".txt"),
                              TEXT_MAX_BYTES, market)

    ctx.stage = "universe"
    if _sha256(universe_raw) != spec["universe_file_sha256"]:
        raise AuditFailure("universe", "hash_mismatch")
    for market in _MARKETS:
        ctx.stage = market
        item = records[market]
        manifest_item = spec["markets"][market]
        text_digest = _sha256(texts[market])
        if text_digest != manifest_item["sha256"]:
            raise AuditFailure(market, "hash_mismatch")
        if text_digest != manifest_item["text_sha256"]:
            raise AuditFailure(market, "text_hash_mismatch")
        if (_sha256(wires[market]) != item["wire_sha256"]
                or len(wires[market]) != item["wire_bytes"]
                or text_digest != item["text_sha256"]
                or len(texts[market]) != item["text_bytes"]):
            raise AuditFailure("provenance", "provenance_mismatch")

    ctx.stage = "universe"
    universe_ids, universe_sha256 = entry.parse_universe_bytes(universe_raw, "universe")

    # One normalization per market, from the original wire bytes and header.
    ctx.stage = "decode"
    for market in _MARKETS:
        _normalize(codec, market, records[market], wires[market], texts[market])

    market_inputs = {}
    for market in _MARKETS:
        market_inputs[market] = entry.MarketInput(
            market, entry.ENCODING_UTF8, texts[market],
            spec["markets"][market]["text_sha256"])
    inputs = entry.Inputs(
        manifest_sha256=manifest_sha256,
        event_id=spec["event_id"],
        source_date=spec["source_date"],
        revision=spec["revision"],
        parent_event_id=spec["parent_event_id"],
        observed_at=spec["observed_at"],
        universe=universe_ids,
        universe_file_sha256=spec["universe_file_sha256"],
        universe_sha256=universe_sha256,
        markets=market_inputs,
    )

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
        "wire_text_binding_verified": True,
        "database_write_enforced": False,
        "prepared": prep.prepared,
        "parser_report": prep.report,
        "claims": _claims(),
    }
    return VerifiedBundle(result=result, entry=entry, dependencies=deps, inputs=inputs,
                          prepared=prep)


def verify_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                  required_mode, ctx=None):
    """Verify one v2 bundle; return a ``VerifiedBundle`` or raise a fixed-label failure.

    Trusted in-process API.  ``prepared`` is the pinned entry's ``Prepared`` (event,
    rows, report, prepared) built from the bytes read once during this call, so a
    future same-process consumer can submit it without rereading files.  Nested data
    are plain mutable objects: not a security capability, and nothing here enforces
    a later database write.  Never writes.  A caller-supplied ``ctx`` keeps its
    ``command``; it needs writable ``command, stage, bundle, entry, codec``.
    KeyboardInterrupt propagates (only the CLI redacts it).
    """
    ctx = _Ctx() if ctx is None else ctx
    return _verify(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                   required_mode, ctx)


def audit_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                 required_mode, ctx=None):
    """Audit one bundle; return the result dict (same object as ``verify_bundle().result``)."""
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


def _instance_of(exc, owner, name):
    cls = getattr(owner, name, None) if owner is not None else None
    return isinstance(cls, type) and isinstance(exc, cls)


def _classify(exc, ctx):
    if isinstance(exc, KeyboardInterrupt):
        stage, code, exit_code = ctx.stage, "interrupted", EXIT_INTERRUPTED
    elif isinstance(exc, AuditFailure) or _instance_of(
        exc, getattr(ctx, "bundle", None), "BundleFailure"
    ) or _instance_of(exc, getattr(ctx, "entry", None), "CliFailure"):
        stage = getattr(exc, "stage", None)
        code = getattr(exc, "code", None)
        exit_code = getattr(exc, "exit_code", None)
    elif _instance_of(exc, getattr(ctx, "codec", None), "WireEncodingError"):
        mapped = _wire_failure(exc)
        stage, code, exit_code = mapped.stage, mapped.code, mapped.exit_code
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
