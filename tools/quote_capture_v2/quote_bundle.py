#!/usr/bin/env python3
"""Build an immutable offline quote input bundle from ALREADY archived files.

    python quote_bundle.py build --request PATH --expected-request-sha256 HEX --output DIRECTORY

Thin wrapper around the hash-pinned ``offline_ingest.py`` (same directory) and
its four pinned dependencies.  No downloader, crawler, database, scheduler,
model or trading code.  Parsing, JSON strictness, bounded file reads, manifest
validation and receipt preparation are all delegated to the pinned entry.

Output (exactly five files): universe.json, twse.(txt|archive),
tpex.(txt|archive), provenance.json, manifest.json.  The manifest is published
last with ``os.link`` so a visible manifest.json is always complete.

Exit codes: 0 ok, 2 input/usage/dependency, 3 output filesystem, 4 unexpected,
130 interrupted.  Error JSON contains only fixed labels (never paths, values,
exception text or environment values).
"""

import hashlib
import json
import os
import re
import stat
import sys
import types

__all__ = ["build_bundle", "main"]

REQUEST_SCHEMA = "quote-bundle-request/1"
RESULT_SCHEMA = "quote-bundle-result/1"
ERROR_SCHEMA = "quote-bundle-error/1"
PROVENANCE_SCHEMA = "quote-bundle-provenance/1"
MODE = "archived-replay"
OBSERVATION_BASIS = "caller-declared-replay-time"
MANIFEST_SCHEMA = "offline-quote-input/1"

ENTRY_NAME = "offline_ingest.py"
ENTRY_SHA256 = "b6d6763c262c60b9641d8db7b7790cee3216de879a6f6fa4ec148d286f01f6f6"
ENTRY_MAX_BYTES = 256 * 1024
REQUEST_MAX_BYTES = 64 * 1024
# Directory holding the pinned entry and ./dependencies.  Fixed at import time;
# tests may point it at a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

PENDING_NAME = ".manifest.pending"
MANIFEST_NAME = "manifest.json"
PROVENANCE_NAME = "provenance.json"
MARKETS = ("twse", "tpex")

EXIT_INPUT, EXIT_OUTPUT, EXIT_UNEXPECTED, EXIT_INTERRUPTED = 2, 3, 4, 130

_REQUEST_KEYS = frozenset(("schema", "mode", "recorded_at", "event", "universe", "markets"))
_EVENT_KEYS = frozenset(("event_id", "source_date", "revision", "parent_event_id"))
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_OPTIONS = ("--request", "--expected-request-sha256", "--output")
_CLAIMS = (
    ("historical_availability_verified", False),
    ("source_authenticity_verified", False),
    ("production_deployed", False),
)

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
     "unexpected", "interrupted")
    + tuple("parse_" + c for c in (
        "input", "limit", "format", "header", "date",
        "row", "numeric", "duplicate", "truncated", "footer"))
    + tuple("archive_" + c for c in (
        "type", "size", "base64", "protocol", "frame",
        "opcode", "length", "memo", "terminator", "utf8"))
)

HELP_TEXT = (
    "usage: quote_bundle.py build --request PATH --expected-request-sha256 HEX "
    "--output DIRECTORY\n"
    "Build an immutable offline input bundle from already archived quote files.\n"
    "No network, database, environment or .env access.\n"
)


class BundleFailure(Exception):
    """Handled failure carrying only fixed labels."""

    def __init__(self, stage, code, exit_code=EXIT_INPUT):
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.exit_code = exit_code


class _Ctx:
    def __init__(self):
        self.command = None
        self.stage = "arguments"
        self.reserved = False  # True once os.mkdir of the destination succeeded
        self.entry = None


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _claims():
    return {key: value for key, value in _CLAIMS}


def _canonical_json_bytes(obj):
    text = json.dumps(obj, sort_keys=True, ensure_ascii=True, indent=2, allow_nan=False)
    return (text + "\n").encode("ascii")


# --------------------------------------------------------------------------
# Pinned entry (tiny bootstrap reader; everything else uses the entry itself)
# --------------------------------------------------------------------------


def _read_entry_bytes(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        raise BundleFailure("dependencies", "file_unreadable") from None
    code = None
    data = b""
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                code = "file_not_regular"
            elif info.st_size > ENTRY_MAX_BYTES:
                code = "file_too_large"
            else:
                chunks, total = [], 0
                while total <= ENTRY_MAX_BYTES:
                    chunk = os.read(fd, min(1 << 20, ENTRY_MAX_BYTES + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > ENTRY_MAX_BYTES:
                    code = "file_too_large"
                else:
                    data = b"".join(chunks)
        except OSError:
            code = "file_unreadable"
    finally:
        os.close(fd)
    if code is not None:
        raise BundleFailure("dependencies", code)
    return data


def load_entry():
    """Verify and execute the pinned entry bytes as a fresh module (every call)."""
    path = os.path.join(SCRIPT_DIR, ENTRY_NAME)
    raw = _read_entry_bytes(path)
    if _sha256(raw) != ENTRY_SHA256:
        raise BundleFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType("quote_bundle_pinned_offline_ingest")
    module.__file__ = path
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        raise BundleFailure("dependencies", "dependency_load_failed") from None
    return module


# --------------------------------------------------------------------------
# Request -> manifest -> verified inputs
# --------------------------------------------------------------------------


def _check_output_arg(output):
    if type(output) is not str or not output or "\x00" in output:
        raise BundleFailure("arguments", "output_invalid")
    if os.path.basename(output) in ("", ".", ".."):
        raise BundleFailure("arguments", "output_invalid")
    return output


def _schema_invalid(entry):
    return entry.CliFailure("manifest", "schema_invalid", entry.EXIT_INPUT)


def _derive_manifest(entry, raw):
    doc = entry.strict_json_loads(raw, "manifest")
    if type(doc) is not dict or set(doc) != _REQUEST_KEYS:
        raise _schema_invalid(entry)
    if type(doc["schema"]) is not str or doc["schema"] != REQUEST_SCHEMA:
        raise _schema_invalid(entry)
    if type(doc["mode"]) is not str or doc["mode"] != MODE:
        raise _schema_invalid(entry)
    event = doc["event"]
    if type(event) is not dict or set(event) != _EVENT_KEYS:
        raise _schema_invalid(entry)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "event": dict(event, observed_at=doc["recorded_at"]),
        "universe": doc["universe"],
        "markets": doc["markets"],
    }
    # Validates recorded_at (as observed_at), event, universe and markets.
    spec = entry.validate_manifest(manifest)
    return doc["recorded_at"], manifest, spec


def _load_inputs(entry, request_path, spec, manifest_sha256, ctx):
    base = os.path.dirname(request_path)
    ctx.stage = "universe"
    universe_raw = entry.read_bounded_file(
        os.path.join(base, spec["universe_path"]), entry.UNIVERSE_MAX_BYTES, "universe"
    )
    if _sha256(universe_raw) != spec["universe_file_sha256"]:
        raise entry.CliFailure("universe", "hash_mismatch", entry.EXIT_INPUT)
    markets = {}
    for market in MARKETS:
        ctx.stage = market
        item = spec["markets"][market]
        cap = (entry.UTF8_BODY_MAX_BYTES if item["encoding"] == entry.ENCODING_UTF8
               else entry.ARCHIVE_MAX_BYTES)
        data = entry.read_bounded_file(os.path.join(base, item["path"]), cap, market)
        if _sha256(data) != item["sha256"]:
            raise entry.CliFailure(market, "hash_mismatch", entry.EXIT_INPUT)
        markets[market] = entry.MarketInput(market, item["encoding"], data, item["text_sha256"])
    # All raw hashes verified; decoding starts only now.
    ctx.stage = "universe"
    ids, universe_sha256 = entry.parse_universe_bytes(universe_raw, "universe")
    inputs = entry.Inputs(
        manifest_sha256=manifest_sha256,
        event_id=spec["event_id"],
        source_date=spec["source_date"],
        revision=spec["revision"],
        parent_event_id=spec["parent_event_id"],
        observed_at=spec["observed_at"],
        universe=ids,
        universe_file_sha256=spec["universe_file_sha256"],
        universe_sha256=universe_sha256,
        markets=markets,
    )
    return inputs, universe_raw


# --------------------------------------------------------------------------
# Output publication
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


def _publish(output, files, manifest_bytes, ctx):
    """Reserve ``output`` and write the bundle.  Never deletes anything."""
    try:
        os.mkdir(output, 0o700)
    except FileExistsError:
        raise BundleFailure("output", "output_exists", EXIT_OUTPUT) from None
    except (FileNotFoundError, NotADirectoryError):
        raise BundleFailure("output", "output_parent_missing", EXIT_OUTPUT) from None
    except (OSError, ValueError):
        raise BundleFailure("output", "output_failed", EXIT_OUTPUT) from None
    ctx.reserved = True
    dir_fd = -1
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        dir_fd = os.open(output, flags)
        for name, data in files:
            _write_file(dir_fd, name, data)
        _write_file(dir_fd, PENDING_NAME, manifest_bytes)
        os.link(PENDING_NAME, MANIFEST_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd,
                follow_symlinks=False)
        os.unlink(PENDING_NAME, dir_fd=dir_fd)
        os.fsync(dir_fd)
    except (OSError, NotImplementedError):
        raise BundleFailure("output", "output_failed", EXIT_OUTPUT) from None
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def _build(request_path, expected_request_sha256, output_dir, ctx):
    ctx.stage = "arguments"
    _check_output_arg(output_dir)
    if type(expected_request_sha256) is not str or _HEX64_RE.fullmatch(expected_request_sha256) is None:
        raise BundleFailure("arguments", "hash_format_invalid")
    if type(request_path) is not str:
        raise BundleFailure("arguments", "usage_error")

    ctx.stage = "dependencies"
    entry = ctx.entry = load_entry()

    ctx.stage = "request"
    raw = entry.read_bounded_file(request_path, REQUEST_MAX_BYTES, "manifest")
    request_sha256 = _sha256(raw)
    if request_sha256 != expected_request_sha256:
        raise entry.CliFailure("manifest", "hash_mismatch", entry.EXIT_INPUT)
    recorded_at, manifest, spec = _derive_manifest(entry, raw)
    manifest_bytes = _canonical_json_bytes(manifest)
    manifest_sha256 = _sha256(manifest_bytes)

    inputs, universe_raw = _load_inputs(entry, request_path, spec, manifest_sha256, ctx)

    ctx.stage = "dependencies"
    deps = entry.load_pinned_dependencies()
    prep = entry.prepare_inputs(inputs, deps, ctx)

    ctx.stage = "output"
    provenance_bytes = _canonical_json_bytes({
        "schema": PROVENANCE_SCHEMA,
        "mode": MODE,
        "recorded_at": recorded_at,
        "observation_basis": OBSERVATION_BASIS,
        "original_observed_at": None,
        "request_sha256": request_sha256,
        "manifest_sha256": manifest_sha256,
        "claims": _claims(),
    })
    files = [(spec["universe_path"], universe_raw)]
    for market in MARKETS:
        files.append((spec["markets"][market]["path"], inputs.markets[market].data))
    files.append((PROVENANCE_NAME, provenance_bytes))
    _publish(output_dir, files, manifest_bytes, ctx)

    return {
        "schema": RESULT_SCHEMA,
        "command": "build",
        "status": "created",
        "request_sha256": request_sha256,
        "manifest_sha256": manifest_sha256,
        "provenance_sha256": _sha256(provenance_bytes),
        "prepared": prep.prepared,
        "parser_report": prep.report,
        "claims": _claims(),
    }


def build_bundle(request_path, expected_request_sha256, output_dir, ctx=None):
    """Build the bundle; return the result dict or raise a fixed-label failure.

    Raised exceptions get ``output_may_be_partial`` (bool) set when possible.
    """
    ctx = _Ctx() if ctx is None else ctx
    try:
        return _build(request_path, expected_request_sha256, output_dir, ctx)
    except BaseException as exc:
        try:
            exc.output_may_be_partial = bool(ctx.reserved)
        except Exception:
            pass
        raise


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parse_args(args):
    """Return None for help, else (request, expected_sha256, output).  Never echoes."""
    if args in (["--help"], ["-h"], ["build", "--help"], ["build", "-h"]):
        return None
    usage = BundleFailure("arguments", "usage_error")
    if len(args) != 7 or type(args[0]) is not str or args[0] != "build":
        raise usage
    values = {}
    for i in range(1, 7, 2):
        option, value = args[i], args[i + 1]
        if type(option) is not str or option not in _OPTIONS or option in values:
            raise usage
        if type(value) is not str:
            raise usage
        values[option] = value
    return values["--request"], values["--expected-request-sha256"], values["--output"]


def _classify(exc, ctx):
    if isinstance(exc, KeyboardInterrupt):
        stage, code, exit_code = ctx.stage, "interrupted", EXIT_INTERRUPTED
    elif isinstance(exc, BundleFailure) or (
        ctx.entry is not None and isinstance(exc, ctx.entry.CliFailure)
    ):
        stage, code, exit_code = exc.stage, exc.code, exc.exit_code
    else:
        stage, code, exit_code = ctx.stage, "unexpected", EXIT_UNEXPECTED
    if stage == "manifest":
        stage = "request"
    if stage not in STAGES:
        stage = "internal"
    if code not in CODES:
        code = "unexpected"
    if exit_code not in (EXIT_INPUT, EXIT_OUTPUT, EXIT_UNEXPECTED, EXIT_INTERRUPTED):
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
        if args and type(args[0]) is str and args[0] == "build":
            ctx.command = "build"
        parsed = _parse_args(args)
        if parsed is None:
            try:
                sys.stdout.write(HELP_TEXT)
                sys.stdout.flush()
            except (OSError, ValueError):
                return EXIT_UNEXPECTED
            return 0
        result = build_bundle(*parsed, ctx=ctx)
        ctx.stage = "output"
        line = json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            raise BundleFailure("output", "output_failed", EXIT_UNEXPECTED) from None
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        return _report(ctx, *_classify(exc, ctx))


if __name__ == "__main__":
    raise SystemExit(main())
