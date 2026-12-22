#!/usr/bin/env python3
"""Single-invocation two-market quote capture into an offline quote input bundle.

    python quote_capture.py capture --request PATH --expected-request-sha256 HEX \
        --output DIRECTORY --allow-network
    python quote_capture.py --help

One run: validate request/universe/pins/output preflight, GET one fixed TWSE CSV
and then one fixed TPEX CSV (HTTPS, no redirect, no retry, no proxy), decode both
bodies, run the pinned parser, and publish five files with the pinned publisher.
Not a daemon, scheduler or generic crawler.

Time semantics: timestamps come from the LOCAL UTC wall clock and a local
monotonic clock.  They are neither trusted timestamps nor the source's
publication time.  The server ``Date`` header and the requested trading date are
never used as observation time.  The per-market 60 s budget is SOFT: it is
checked before/after each blocking phase and read, and the socket timeout is
lowered to the remaining budget (<= 30 s), but DNS resolution, TLS handshake
and OS scheduling can exceed it.  It is not a hard global deadline.

Coupling: this file deliberately reuses private helpers of the hash-pinned
``quote_bundle.py`` (``_publish``, ``_canonical_json_bytes``, ``_check_output_arg``)
and the pinned entry.  A change of those pins requires reviewing this file.

Exit codes: 0 ok, 2 input/dependency/parse, 3 filesystem, 4 unexpected,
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
RESULT_SCHEMA = "quote-capture-result/1"
ERROR_SCHEMA = "quote-capture-error/1"
PROVENANCE_SCHEMA = "quote-capture-provenance/1"
MANIFEST_SCHEMA = "offline-quote-input/1"
MODE = "http-capture"
OBSERVATION_BASIS = "local-receive-clock"

BUNDLE_NAME = "quote_bundle.py"
BUNDLE_SHA256 = "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d"
BUNDLE_MAX_BYTES = 256 * 1024
REQUEST_MAX_BYTES = 64 * 1024
# Directory holding the pinned files.  Fixed at import time; tests may point it at a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

MARKETS = ("twse", "tpex")
MIN_SOURCE_DATE = datetime.date(2009, 1, 1)
BODY_MAX_BYTES = 8 * 1024 * 1024
READ_CHUNK = 64 * 1024
SOCKET_TIMEOUT_S = 30.0
BUDGET_NS = 60 * 1_000_000_000
PLACEHOLDER_TS = "2026-01-01T00:00:00.000000Z"
USER_AGENT = "stock-research-quote-capture/1"
# Fixed Debian/Linux image trust store (see README); not read from the environment.
CA_FILE = "/etc/ssl/certs/ca-certificates.crt"

PROFILES = {
    "twse": ("twse-csv-mi-index/1", "www.twse.com.tw"),
    "tpex": ("tpex-csv-daily-quotes/1", "www.tpex.org.tw"),
}
_HEADERS = (
    ("Accept", "text/csv"),
    ("Accept-Encoding", "identity"),
    ("User-Agent", USER_AGENT),
)
_MIMES = frozenset(("text/csv", "application/csv", "text/plain", "application/octet-stream"))
_CHARSET_RE = re.compile(r'charset[ \t]*=[ \t]*(?:"(?:utf-8|utf8)"|(?:utf-8|utf8))', re.I)
_LENGTH_RE = re.compile(r"(?:0|[1-9][0-9]{0,11})", re.ASCII)
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)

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
    "usage: quote_capture.py capture --request PATH --expected-request-sha256 HEX "
    "--output DIRECTORY --allow-network\n"
    "Capture one TWSE and one TPEX CSV quote file over HTTPS (single run, no retry)\n"
    "and publish an offline input bundle.  --allow-network is required.\n"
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
# Pinned bundle (tiny bootstrap reader; same pattern as bundle.load_entry)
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
        raise CaptureFailure("dependencies", code)
    return data


def _load_bundle():
    """Verify and execute the pinned quote_bundle.py as a fresh module (every call)."""
    path = os.path.join(SCRIPT_DIR, BUNDLE_NAME)
    raw = _read_pinned_bytes(path)
    if _sha256(raw) != BUNDLE_SHA256:
        raise CaptureFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType("quote_capture_pinned_quote_bundle")
    module.__file__ = path
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        raise CaptureFailure("dependencies", "dependency_load_failed") from None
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


def _check_response(market, response):
    """Validate status and headers; return (normalized_mime, content_length|None)."""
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
    parts = ctype[0].split(";")
    mime = parts[0].strip().lower()
    if mime not in _MIMES or len(parts) > 2:
        raise fail("content_type_rejected")
    if len(parts) == 2 and _CHARSET_RE.fullmatch(parts[1].strip()) is None:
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
    return mime, length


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


def _fetch(market, source_date, previous_completed):
    """One GET; returns (body, record).  Always closes response and connection."""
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
        mime, length = _check_response(market, response)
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
        "content_type": mime,
        "body_sha256": _sha256(body),
        "body_bytes": len(body),
    }
    return body, record, completed


# --------------------------------------------------------------------------
# Capture
# --------------------------------------------------------------------------


def _capture(request_path, expected_sha256, output, ctx):
    ctx.stage = "arguments"
    if _HEX64_RE.fullmatch(expected_sha256) is None:
        raise CaptureFailure("arguments", "hash_format_invalid")

    ctx.stage = "dependencies"
    bundle = ctx.bundle = _load_bundle()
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

    bodies, records, previous = {}, {}, None
    for market in MARKETS:
        ctx.stage = market
        bodies[market], records[market], previous = _fetch(market, source_date, previous)

    ctx.stage = "decode"
    markets_doc, market_inputs = {}, {}
    for market in MARKETS:
        try:
            text = bodies[market].decode("utf-8", "strict")  # BOM stays in the string
        except UnicodeDecodeError:
            raise CaptureFailure("decode", "utf8_invalid") from None
        markets_doc[market] = {
            "path": market + ".txt", "encoding": "utf8",
            "sha256": _sha256(bodies[market]),
            "text_sha256": _sha256(text.encode("utf-8")),
        }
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
            market, item["encoding"], bodies[market], item["text_sha256"])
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
    files = [(spec["universe_path"], universe_raw)]
    for market in MARKETS:
        files.append((market + ".txt", bodies[market]))
    files.append((bundle.PROVENANCE_NAME, provenance_bytes))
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
