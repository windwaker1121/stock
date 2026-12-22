#!/usr/bin/env python3
"""Single-invocation two-market quote capture (v2) into a seven-file offline bundle.

    python quote_capture_v2.py capture --request PATH --expected-request-sha256 HEX \
        --output DIRECTORY --allow-network
    python quote_capture_v2.py --help

One run: validate request/universe/pins/output preflight, GET one fixed TWSE CSV
and then one fixed TPEX CSV (HTTPS, no redirect, no retry, no proxy), keep the
exact wire bytes, normalize both bodies to UTF-8 with the hash-pinned shared
``wire_encoding.py`` (UTF-8 or MS950/CP950 per the Content-Type header), run the
pinned parser on the normalized text, and publish seven files with the pinned
publisher: universe.json, twse.http.bin, tpex.http.bin, twse.txt, tpex.txt,
provenance.json, manifest.json.  Not a daemon, scheduler or generic crawler.
There is no audit, apply or database function in this file.

Time semantics: timestamps come from the LOCAL UTC wall clock and a local
monotonic clock.  They are neither trusted timestamps nor the source's
publication time.  The server ``Date`` header and the requested trading date are
never used as observation time.  ``observed_at`` is the TPEX completion time.
The per-market 60 s budget is SOFT: it is checked before/after each blocking
phase and read, and the socket timeout is lowered to the remaining budget
(<= 30 s), but DNS resolution, TLS handshake and OS scheduling can exceed it.
It is not a hard global deadline, and wall time and monotonic time are not
assumed to advance equally.

Coupling (private helpers, reviewed whenever a pin changes):
  * ``quote_bundle.py`` (pinned): ``_publish``, ``_canonical_json_bytes``,
    ``_check_output_arg``, ``load_entry``, ``PROVENANCE_NAME``, ``BundleFailure``.
  * the pinned entry ``offline_ingest.py`` (reached through ``load_entry``):
    ``validate_manifest``, ``prepare_inputs``, ``MarketInput``, ``Inputs`` etc.
  * ``wire_encoding.py`` (pinned, shared codec): ONLY ``parse_content_type``,
    ``normalize_body`` and ``WireEncodingError``.  This file does not
    reimplement its Content-Type grammar or its decode policy.
Both pinned modules are read (bounded, regular file, no symlink), hashed and
compiled from their bytes before anything is executed, and both are loaded
before any HTTP.  Neither is imported by name; ``sys.modules`` is ignored.
The v1 capture module is never imported or patched.

Exit codes: 0 ok, 2 input/dependency/parse/decode, 3 filesystem, 4 unexpected,
5 transport/clock, 130 interrupted.  Error JSON holds fixed labels only.
"""

import datetime
import hashlib
import http.client
import json
import os
import re
import ssl
import stat
import sys
import time
import types

__all__ = ["main"]

REQUEST_SCHEMA = "quote-capture-request/1"
RESULT_SCHEMA = "quote-capture-result/2"
ERROR_SCHEMA = "quote-capture-error/2"
PROVENANCE_SCHEMA = "quote-capture-provenance/2"
MANIFEST_SCHEMA = "offline-quote-input/1"
MODE = "http-capture"
OBSERVATION_BASIS = "local-receive-clock"

BUNDLE_NAME = "quote_bundle.py"
BUNDLE_SHA256 = "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d"
WIRE_NAME = "wire_encoding.py"
WIRE_SHA256 = "0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5"
WIRE_PROFILE = "quote-wire-codec/1"
PIN_MAX_BYTES = 256 * 1024
REQUEST_MAX_BYTES = 64 * 1024
# Directory holding the pinned files.  Fixed at import time; tests may point it at a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

MARKETS = ("twse", "tpex")
UNIVERSE_NAME = "universe.json"
MIN_SOURCE_DATE = datetime.date(2009, 1, 1)
BODY_MAX_BYTES = 8 * 1024 * 1024
READ_CHUNK = 64 * 1024
SOCKET_TIMEOUT_S = 30.0
BUDGET_NS = 60 * 1_000_000_000
PLACEHOLDER_TS = "2026-01-01T00:00:00.000000Z"
USER_AGENT = "stock-research-quote-capture/2"
# Fixed Debian/Linux image trust store (see README); not read from the environment.
CA_FILE = "/etc/ssl/certs/ca-certificates.crt"

PROFILES = {
    "twse": ("twse-csv-mi-index/2", "www.twse.com.tw"),
    "tpex": ("tpex-csv-daily-quotes/2", "www.tpex.org.tw"),
}
_HEADERS = (
    ("Accept", "text/csv"),
    ("Accept-Encoding", "identity"),
    ("User-Agent", USER_AGENT),
)
_LENGTH_RE = re.compile(r"(?:0|[1-9][0-9]{0,11})", re.ASCII)
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_CHARSET_CODEC = frozenset(((None, "utf-8"), ("utf-8", "utf-8"), ("ms950", "cp950")))

EXIT_INPUT, EXIT_OUTPUT, EXIT_UNEXPECTED, EXIT_TRANSPORT, EXIT_INTERRUPTED = 2, 3, 4, 5, 130
_EXITS = (EXIT_INPUT, EXIT_OUTPUT, EXIT_UNEXPECTED, EXIT_TRANSPORT, EXIT_INTERRUPTED)

_CLAIMS = (
    ("historical_availability_verified", False),
    ("source_authenticity_verified", False),
    ("production_deployed", False),
)
_VALUE_OPTIONS = ("--request", "--expected-request-sha256", "--output")

STAGES = frozenset(
    ("arguments", "request", "universe", "twse", "tpex", "dependencies", "decode",
     "parse", "prepare", "output", "internal")
)
CODES = frozenset(
    ("usage_error", "hash_format_invalid", "file_unreadable", "file_not_regular",
     "file_too_large", "hash_mismatch", "json_invalid", "schema_invalid",
     "universe_invalid", "dependency_hash_mismatch", "dependency_load_failed",
     "utf8_invalid", "archive_rejected", "text_hash_mismatch", "parse_rejected",
     "report_mismatch", "no_selected_rows", "prepare_rejected", "unexpected_result",
     "output_invalid", "output_parent_missing", "output_exists", "output_failed",
     "unexpected", "interrupted",
     # wire normalization (exit 2)
     "decode_failed", "utf8_too_large",
     # transport / clock (exit 5)
     "transport_failed", "timeout", "budget_exceeded", "status_rejected",
     "content_type_rejected", "content_encoding_rejected",
     "transfer_encoding_rejected", "header_duplicate", "content_length_invalid",
     "body_too_large", "body_empty", "body_incomplete", "clock_invalid",
     "clock_backward")
    + tuple("parse_" + c for c in (
        "input", "limit", "format", "header", "date",
        "row", "numeric", "duplicate", "truncated", "footer"))
    + tuple("archive_" + c for c in (
        "type", "size", "base64", "protocol", "frame",
        "opcode", "length", "memo", "terminator", "utf8"))
)

HELP_TEXT = (
    "usage: quote_capture_v2.py capture --request PATH --expected-request-sha256 HEX "
    "--output DIRECTORY --allow-network\n"
    "Capture one TWSE and one TPEX CSV quote file over HTTPS (single run, no retry),\n"
    "keep the exact wire bytes plus UTF-8 text, and publish a seven-file offline bundle.\n"
    "--allow-network is required.\n"
)


class CaptureFailure(Exception):
    """Handled failure carrying only fixed labels."""

    def __init__(self, stage, code, exit_code=EXIT_INPUT):
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.exit_code = exit_code


class _Ctx:
    """Compatible with the pinned publisher/entry: command, stage, reserved, entry."""

    def __init__(self):
        self.command = None
        self.stage = "arguments"
        self.reserved = False
        self.entry = None
        self.bundle = None
        self.codec = None


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _claims():
    return {key: value for key, value in _CLAIMS}


# --------------------------------------------------------------------------
# Clocks (private helpers; tests patch these two functions)
# --------------------------------------------------------------------------


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _monotonic_ns():
    return time.monotonic_ns()


def _wall(stage):
    value = _utc_now()
    if (type(value) is not datetime.datetime or value.tzinfo is None
            or value.utcoffset() != datetime.timedelta(0) or value.year < 1000):
        raise CaptureFailure(stage, "clock_invalid", EXIT_TRANSPORT)
    return value


def _mono(stage):
    value = _monotonic_ns()
    if type(value) is not int:
        raise CaptureFailure(stage, "clock_invalid", EXIT_TRANSPORT)
    return value


def _format_ts(value):
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _remaining_ns(stage, start_ns):
    """Remaining soft budget; raises when exhausted or the clock went backwards."""
    elapsed = _mono(stage) - start_ns
    if elapsed < 0:
        raise CaptureFailure(stage, "clock_invalid", EXIT_TRANSPORT)
    left = BUDGET_NS - elapsed
    if left <= 0:
        raise CaptureFailure(stage, "budget_exceeded", EXIT_TRANSPORT)
    return left


def _socket_timeout(left_ns):
    return min(SOCKET_TIMEOUT_S, left_ns / 1_000_000_000)


# --------------------------------------------------------------------------
# Pinned modules (tiny bootstrap reader; same pattern as quote_bundle.load_entry)
# --------------------------------------------------------------------------


def _read_pinned_bytes(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        raise CaptureFailure("dependencies", "file_unreadable") from None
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
        raise CaptureFailure("dependencies", code)
    return data


def _load_pinned(name, expected_sha256, module_name):
    """Read, hash-check, compile and only then execute one pinned file (fresh module)."""
    path = os.path.join(SCRIPT_DIR, name)
    raw = _read_pinned_bytes(path)
    if _sha256(raw) != expected_sha256:
        raise CaptureFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType(module_name)
    module.__file__ = path
    try:
        code = compile(raw, path, "exec", dont_inherit=True)
        exec(code, module.__dict__)
    except Exception:
        raise CaptureFailure("dependencies", "dependency_load_failed") from None
    return module


def _load_bundle():
    """Verify and execute the pinned quote_bundle.py as a fresh module (every call)."""
    return _load_pinned(BUNDLE_NAME, BUNDLE_SHA256, "quote_capture_v2_pinned_quote_bundle")


def _load_wire_codec():
    """Verify and execute the pinned shared wire codec as a fresh module (every call)."""
    module = _load_pinned(WIRE_NAME, WIRE_SHA256, "quote_capture_v2_pinned_wire_encoding")
    ok = (getattr(module, "PROFILE", None) == WIRE_PROFILE
          and callable(getattr(module, "parse_content_type", None))
          and callable(getattr(module, "normalize_body", None))
          and isinstance(getattr(module, "WireEncodingError", None), type))
    if not ok:
        raise CaptureFailure("dependencies", "dependency_load_failed")
    return module


# --------------------------------------------------------------------------
# Request validation (before any HTTP)
# --------------------------------------------------------------------------


def _bad_request(entry):
    return entry.CliFailure("manifest", "schema_invalid", entry.EXIT_INPUT)


def _validate_request(entry, raw):
    doc = entry.strict_json_loads(raw, "manifest")
    if type(doc) is not dict or set(doc) != {"schema", "event", "universe"}:
        raise _bad_request(entry)
    if type(doc["schema"]) is not str or doc["schema"] != REQUEST_SCHEMA:
        raise _bad_request(entry)
    event = doc["event"]
    if type(event) is not dict or set(event) != {
            "event_id", "source_date", "revision", "parent_event_id"}:
        raise _bad_request(entry)
    placeholder = {
        "schema": MANIFEST_SCHEMA,
        "event": dict(event, observed_at=PLACEHOLDER_TS),
        "universe": doc["universe"],
        "markets": {m: {"path": m + ".txt", "encoding": "utf8",
                        "sha256": "0" * 64, "text_sha256": "0" * 64} for m in MARKETS},
    }
    spec = entry.validate_manifest(placeholder)
    if spec["source_date"] < MIN_SOURCE_DATE:
        raise _bad_request(entry)
    return event, spec


def _preflight_output(output):
    """Best-effort early rejection; the publisher's mkdir remains the real reservation."""
    try:
        os.lstat(output)
    except FileNotFoundError:
        parent = os.path.dirname(output) or "."
        try:
            ok = stat.S_ISDIR(os.stat(parent).st_mode)
        except OSError:
            ok = False
        if not ok:
            raise CaptureFailure("output", "output_parent_missing", EXIT_OUTPUT) from None
        return
    except NotADirectoryError:
        raise CaptureFailure("output", "output_parent_missing", EXIT_OUTPUT) from None
    except (OSError, ValueError):
        raise CaptureFailure("output", "output_failed", EXIT_OUTPUT) from None
    raise CaptureFailure("output", "output_exists", EXIT_OUTPUT)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _target(market, source_date):
    """Return (profile, host, request-target) for the fixed endpoint of ``market``."""
    profile, host = PROFILES[market]
    if market == "twse":
        path = ("/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date="
                + source_date.strftime("%Y%m%d"))
    else:
        path = ("/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date="
                + source_date.strftime("%Y/%m/%d"))
    return profile, host, path


def _new_connection(host, timeout):
    """HTTPS, port 443; explicit verifying context with a fixed CA file; no proxy.

    Not ``ssl.create_default_context``: that honors SSLKEYLOGFILE and loads default CA
    locations.  A missing CA file raises OSError, handled as ``transport_failed``.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.load_verify_locations(cafile=CA_FILE)
    return http.client.HTTPSConnection(host, 443, timeout=timeout, context=context)


def _set_socket_timeout(conn, seconds):
    sock = getattr(conn, "sock", None)
    if sock is not None:
        sock.settimeout(seconds)


def _check_response(market, response, codec=None):
    """Validate status and headers; return (content_type_header, content_length|None).

    The Content-Type header is required and must be accepted by the pinned shared
    ``codec.parse_content_type``; any rejection (including a missing header) is the
    fixed ``content_type_rejected``.  There is no null or default fallback.
    ``codec`` is the already loaded pinned module; production always passes it.  If a
    caller (an independent test hook) omits it, the pinned module is loaded fresh.
    """
    if codec is None:
        codec = _load_wire_codec()

    def fail(code):
        return CaptureFailure(market, code, EXIT_TRANSPORT)

    status = response.status
    if type(status) is not int or status != 200:
        raise fail("status_rejected")
    seen = {}
    for name, value in response.getheaders():
        if type(name) is not str or type(value) is not str:
            raise fail("transport_failed")
        seen.setdefault(name.lower(), []).append(value)
    for name in ("content-type", "content-encoding", "transfer-encoding", "content-length"):
        if len(seen.get(name, ())) > 1:
            raise fail("header_duplicate")

    ctype = seen.get("content-type")
    if ctype is None:
        raise fail("content_type_rejected")
    header = ctype[0]
    rejected = False
    try:
        parsed = codec.parse_content_type(header)
    except codec.WireEncodingError:
        rejected = True
    if rejected or getattr(parsed, "header", None) != header:
        raise fail("content_type_rejected")

    encoding = seen.get("content-encoding")
    if encoding is not None and encoding[0].strip().lower() != "identity":
        raise fail("content_encoding_rejected")
    transfer = seen.get("transfer-encoding")
    if transfer is not None and (transfer[0].strip().lower() != "chunked"
                                 or "content-length" in seen):
        raise fail("transfer_encoding_rejected")

    length = None
    if "content-length" in seen:
        text = seen["content-length"][0]
        if _LENGTH_RE.fullmatch(text) is None:
            raise fail("content_length_invalid")
        length = int(text)
        if length > BODY_MAX_BYTES:
            raise fail("body_too_large")
    return header, length


def _read_body(market, conn, response, length, start_ns):
    chunks, total = [], 0
    while True:
        left = _remaining_ns(market, start_ns)
        _set_socket_timeout(conn, _socket_timeout(left))
        want = min(READ_CHUNK, BODY_MAX_BYTES + 1 - total)
        chunk = response.read1(want)
        if type(chunk) is not bytes or len(chunk) > want:
            raise CaptureFailure(market, "transport_failed", EXIT_TRANSPORT)
        _remaining_ns(market, start_ns)
        if not chunk:
            break
        total += len(chunk)
        if total > BODY_MAX_BYTES:
            raise CaptureFailure(market, "body_too_large", EXIT_TRANSPORT)
        chunks.append(chunk)
    if total == 0:
        raise CaptureFailure(market, "body_empty", EXIT_TRANSPORT)
    if length is not None and total != length:
        raise CaptureFailure(market, "body_incomplete", EXIT_TRANSPORT)
    return b"".join(chunks)


def _fetch(market, source_date, previous_completed, codec=None):
    """One GET; returns (wire_body, partial_record, completed).

    Always closes response and connection.  The partial record has the transport
    fields plus ``content_type_header``; normalization fields are added later.
    """
    if codec is None:
        codec = _load_wire_codec()
    profile, host, path = _target(market, source_date)
    started = _wall(market)
    if previous_completed is not None and started < previous_completed:
        raise CaptureFailure(market, "clock_backward", EXIT_TRANSPORT)
    start_ns = _mono(market)
    conn = response = None
    try:
        left = _remaining_ns(market, start_ns)
        conn = _new_connection(host, _socket_timeout(left))
        conn.request("GET", path, headers=dict(_HEADERS))
        _set_socket_timeout(conn, _socket_timeout(_remaining_ns(market, start_ns)))
        response = conn.getresponse()
        _remaining_ns(market, start_ns)
        header, length = _check_response(market, response, codec)
        body = _read_body(market, conn, response, length, start_ns)
        completed_ns = _mono(market)
        completed = _wall(market)
    except CaptureFailure:
        raise
    except TimeoutError:
        raise CaptureFailure(market, "timeout", EXIT_TRANSPORT) from None
    except (OSError, http.client.HTTPException, ValueError):
        raise CaptureFailure(market, "transport_failed", EXIT_TRANSPORT) from None
    finally:
        for resource in (response, conn):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
    elapsed = completed_ns - start_ns
    if elapsed < 0:
        raise CaptureFailure(market, "clock_invalid", EXIT_TRANSPORT)
    if elapsed > BUDGET_NS:
        raise CaptureFailure(market, "budget_exceeded", EXIT_TRANSPORT)
    if completed < started:
        raise CaptureFailure(market, "clock_backward", EXIT_TRANSPORT)
    record = {
        "profile": profile,
        "url": "https://" + host + path,
        "started_at": _format_ts(started),
        "completed_at": _format_ts(completed),
        "elapsed_ns": elapsed,
        "status": 200,
        "content_type_header": header,
    }
    return body, record, completed


# --------------------------------------------------------------------------
# Wire -> normalized UTF-8 (delegated to the pinned shared codec)
# --------------------------------------------------------------------------


def _normalize(market, codec, wire, header):
    """Call ``codec.normalize_body`` once; map its fixed codes to the allowlist.

    Returns the codec's DecodedBody after binding checks.  Never forwards codec
    exception text, the header, the body or any path.
    """
    failure = None
    decoded = None
    try:
        decoded = codec.normalize_body(wire, header)
    except codec.WireEncodingError as exc:
        code = getattr(exc, "code", None)
        if code == "decode_failed":
            failure = CaptureFailure("decode", "decode_failed", EXIT_INPUT)
        elif code == "utf8_too_large":
            failure = CaptureFailure("decode", "utf8_too_large", EXIT_INPUT)
        elif code == "wire_too_large":
            failure = CaptureFailure(market, "body_too_large", EXIT_TRANSPORT)
        elif code == "body_empty":
            failure = CaptureFailure(market, "body_empty", EXIT_TRANSPORT)
        elif getattr(exc, "stage", None) == "header":
            failure = CaptureFailure(market, "content_type_rejected", EXIT_TRANSPORT)
        else:
            failure = CaptureFailure("decode", "unexpected_result", EXIT_UNEXPECTED)
    if failure is not None:
        raise failure from None

    ct = decoded.content_type
    utf8 = decoded.utf8
    ok = (
        type(utf8) is bytes and 0 < len(utf8) <= BODY_MAX_BYTES
        and type(decoded.wire_bytes) is int and decoded.wire_bytes == len(wire)
        and type(decoded.utf8_bytes) is int and decoded.utf8_bytes == len(utf8)
        and decoded.wire_sha256 == _sha256(wire)
        and decoded.utf8_sha256 == _sha256(utf8)
        and type(ct.header) is str and ct.header == header
        and type(ct.mime) is str and ct.mime == ct.mime.lower()
        and (ct.charset, ct.codec) in _CHARSET_CODEC
    )
    if not ok:
        raise CaptureFailure("decode", "unexpected_result", EXIT_UNEXPECTED)
    return decoded


# --------------------------------------------------------------------------
# Capture
# --------------------------------------------------------------------------


def _capture(request_path, expected_sha256, output, ctx):
    ctx.stage = "arguments"
    if _HEX64_RE.fullmatch(expected_sha256) is None:
        raise CaptureFailure("arguments", "hash_format_invalid")

    # Both pinned modules are verified and loaded before any HTTP.
    ctx.stage = "dependencies"
    bundle = ctx.bundle = _load_bundle()
    codec = ctx.codec = _load_wire_codec()
    ctx.stage = "arguments"
    bundle._check_output_arg(output)
    ctx.stage = "dependencies"
    entry = ctx.entry = bundle.load_entry()
    deps = entry.load_pinned_dependencies()

    ctx.stage = "request"
    raw = entry.read_bounded_file(request_path, REQUEST_MAX_BYTES, "manifest")
    request_sha256 = _sha256(raw)
    if request_sha256 != expected_sha256:
        raise entry.CliFailure("manifest", "hash_mismatch", entry.EXIT_INPUT)
    event, spec = _validate_request(entry, raw)
    source_date = spec["source_date"]

    ctx.stage = "universe"
    universe_raw = entry.read_bounded_file(
        os.path.join(os.path.dirname(request_path), spec["universe_path"]),
        entry.UNIVERSE_MAX_BYTES, "universe")
    if _sha256(universe_raw) != spec["universe_file_sha256"]:
        raise entry.CliFailure("universe", "hash_mismatch", entry.EXIT_INPUT)
    universe_ids, universe_sha256 = entry.parse_universe_bytes(universe_raw, "universe")

    ctx.stage = "output"
    _preflight_output(output)

    # Raw wire bytes are kept exactly; nothing is decoded until both are received.
    wires, records, previous = {}, {}, None
    for market in MARKETS:
        ctx.stage = market
        wires[market], records[market], previous = _fetch(
            market, source_date, previous, codec)

    # One normalization per market with the original Content-Type header.
    ctx.stage = "decode"
    decoded = {}
    for market in MARKETS:
        decoded[market] = _normalize(
            market, codec, wires[market], records[market]["content_type_header"])
    ctx.stage = "decode"

    markets_doc, market_inputs = {}, {}
    for market in MARKETS:
        d = decoded[market]
        ct = d.content_type
        markets_doc[market] = {
            "path": market + ".txt", "encoding": "utf8",
            "sha256": d.utf8_sha256, "text_sha256": d.utf8_sha256,
        }
        records[market].update({
            "content_type": ct.mime,
            "charset": ct.charset,
            "codec": ct.codec,
            "wire_path": market + ".http.bin",
            "wire_sha256": d.wire_sha256,
            "wire_bytes": d.wire_bytes,
            "text_path": market + ".txt",
            "text_sha256": d.utf8_sha256,
            "text_bytes": d.utf8_bytes,
        })
    observed_at = records["tpex"]["completed_at"]
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "event": dict(event, observed_at=observed_at),
        "universe": {"path": spec["universe_path"], "sha256": spec["universe_file_sha256"]},
        "markets": markets_doc,
    }
    final_spec = entry.validate_manifest(manifest)
    manifest_bytes = bundle._canonical_json_bytes(manifest)
    manifest_sha256 = _sha256(manifest_bytes)
    for market in MARKETS:
        item = final_spec["markets"][market]
        market_inputs[market] = entry.MarketInput(
            market, item["encoding"], decoded[market].utf8, item["text_sha256"])
    inputs = entry.Inputs(
        manifest_sha256=manifest_sha256,
        event_id=final_spec["event_id"],
        source_date=final_spec["source_date"],
        revision=final_spec["revision"],
        parent_event_id=final_spec["parent_event_id"],
        observed_at=final_spec["observed_at"],
        universe=universe_ids,
        universe_file_sha256=final_spec["universe_file_sha256"],
        universe_sha256=universe_sha256,
        markets=market_inputs,
    )
    # Fixed parser/receipt preparation, exactly once, before any output mkdir.
    prep = entry.prepare_inputs(inputs, deps, ctx)

    ctx.stage = "output"
    provenance_bytes = bundle._canonical_json_bytes({
        "schema": PROVENANCE_SCHEMA,
        "mode": MODE,
        "observation_basis": OBSERVATION_BASIS,
        "request_sha256": request_sha256,
        "manifest_sha256": manifest_sha256,
        "original_published_at": None,
        "markets": records,
        "claims": _claims(),
    })
    files = [
        (UNIVERSE_NAME, universe_raw),
        ("twse.http.bin", wires["twse"]),
        ("tpex.http.bin", wires["tpex"]),
        ("twse.txt", decoded["twse"].utf8),
        ("tpex.txt", decoded["tpex"].utf8),
        (bundle.PROVENANCE_NAME, provenance_bytes),
    ]
    bundle._publish(output, files, manifest_bytes, ctx)

    return {
        "schema": RESULT_SCHEMA,
        "command": "capture",
        "status": "created",
        "request_sha256": request_sha256,
        "manifest_sha256": manifest_sha256,
        "provenance_sha256": _sha256(provenance_bytes),
        "prepared": prep.prepared,
        "parser_report": prep.report,
        "claims": _claims(),
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parse_args(args):
    """Return None for help, else (request, expected_sha256, output).  Never echoes."""
    if args in (["--help"], ["-h"], ["capture", "--help"], ["capture", "-h"]):
        return None
    usage = CaptureFailure("arguments", "usage_error")
    if not args or any(type(a) is not str for a in args) or args[0] != "capture":
        raise usage
    values, allow, i = {}, False, 1
    while i < len(args):
        option = args[i]
        if option == "--allow-network":
            if allow:
                raise usage
            allow = True
            i += 1
        elif option in _VALUE_OPTIONS:
            if option in values or i + 1 >= len(args):
                raise usage
            values[option] = args[i + 1]
            i += 2
        else:
            raise usage
    if not allow or set(values) != set(_VALUE_OPTIONS):
        raise usage
    return values["--request"], values["--expected-request-sha256"], values["--output"]


def _classify(exc, ctx):
    if isinstance(exc, KeyboardInterrupt):
        stage, code, exit_code = ctx.stage, "interrupted", EXIT_INTERRUPTED
    elif isinstance(exc, CaptureFailure) or (
        ctx.bundle is not None and isinstance(exc, ctx.bundle.BundleFailure)
    ) or (ctx.entry is not None and isinstance(exc, ctx.entry.CliFailure)):
        stage, code, exit_code = exc.stage, exc.code, exc.exit_code
    else:
        stage, code, exit_code = ctx.stage, "unexpected", EXIT_UNEXPECTED
    if stage == "manifest":
        stage = "request"
    if stage not in STAGES:
        stage = "internal"
    if code not in CODES:
        code = "unexpected"
    if exit_code not in _EXITS:
        exit_code = EXIT_UNEXPECTED
    return stage, code, exit_code


def _report(ctx, stage, code, exit_code):
    obj = {
        "schema": ERROR_SCHEMA,
        "command": ctx.command,
        "status": "error",
        "stage": stage,
        "code": code,
        "output_may_be_partial": bool(ctx.reserved),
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
        if args and type(args[0]) is str and args[0] == "capture":
            ctx.command = "capture"
        parsed = _parse_args(args)
        if parsed is None:
            try:
                sys.stdout.write(HELP_TEXT)
                sys.stdout.flush()
            except (OSError, ValueError):
                return EXIT_UNEXPECTED
            return 0
        result = _capture(*parsed, ctx)
        ctx.stage = "output"
        line = json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            raise CaptureFailure("output", "output_failed", EXIT_UNEXPECTED) from None
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        return _report(ctx, *_classify(exc, ctx))


if __name__ == "__main__":
    raise SystemExit(main())
