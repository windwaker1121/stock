#!/usr/bin/env python3
"""Same-process verify-then-apply for one seven-file v2 http-capture quote bundle.

    python verified_ingest_v2.py apply --manifest PATH --expected-manifest-sha256 HEX \
        --expected-provenance-sha256 HEX --require-mode http-capture
    python verified_ingest_v2.py --help

Small adaptation of the validated v1 ``verified_ingest.py``.  One invocation = one
``provenance_audit_v2.verify_bundle`` call (every input file is read and hashed
exactly once there, wire bytes are normalized by the pinned codec and bound to the
retained text) followed by at most one connection attempt and one
``receipts.submit_event`` call with the *returned, in-memory* ``prepared.event`` /
``prepared.rows``.  Nothing is reread, reparsed, re-prepared or re-audited after
verification; the legacy ``offline_ingest.run_apply`` (which rereads files) is
never called.  There is no archived-replay path, no v1 fallback, no retry.

Scope (deliberately narrow):
  * The provenance gate covers THIS invocation only.  The receipt schema is
    unchanged, the result reports ``provenance_sha256`` and
    ``wire_text_binding_verified`` (not per-market wire hashes); the sidecar and wire
    hashes are NOT stored in the database, and other writers (including ``offline_ingest.py apply``) are not
    constrained.  No ``database_write_enforced`` claim is emitted.
  * Internal-consistency check only: no authenticity, signature, trusted time or
    historical-availability claim; request bytes are not verified.
  * Receipt identity depends on the retained normalized text and the event
    metadata only.  Raw-wire variants that normalize to the SAME text with the SAME
    event metadata are the same database event even if the sidecar hash differs.
    A BOM or newline change alters the text hash and therefore the receipt
    metadata even when the numeric rows are equal.
  * No HTTP, crawler, scheduler, training, trading, retries, sidecar table or SQL
    authored here.  Initialization stays the separate, unchanged
    ``offline_ingest.py init``.

Bootstrap: ``provenance_audit_v2.py`` (same directory) is read with a bounded
(256 KiB), regular-file, no-symlink read; its SHA-256 is checked against
``AUDITOR_SHA256`` and only then are the verified bytes compiled and executed as a
fresh module.  It is never imported by name, so a module of that name on
``sys.path`` or in ``sys.modules`` is ignored.  The auditor pins ``wire_encoding.py``
and ``quote_bundle.py``; the latter pins ``offline_ingest.py``, which pins the four
dependencies.  No pin is changed here.

Intentional coupling to private helpers of the hash-pinned ``offline_ingest.py``
(safe only because its bytes are pinned two levels down):
  * ``_scrub_libpq_environment()`` - removes PG* from this process's environment;
  * ``_ConnectionFactory(ingestion, env, ctx)`` - one attempt, delay 0, sets
    ``ctx.db_started``;
  * ``_call_db(operation, deps, factory, stage)`` - runs once and maps failures to
    ``CliFailure`` (including the conservative ``unknown`` flag and the validated
    ``sqlstate``);
  * ``CliFailure``, ``Prepared``, ``Dependencies``, ``read_postgres_env``.
Coupling to the pinned auditor: ``verify_bundle(..., ctx)``, ``VerifiedBundle``
(``result entry dependencies inputs prepared``), ``AuditFailure`` and the ``_Ctx``
field names ``command stage bundle entry codec``.  Commit, rollback, close and error
handling stay with the pinned ``ingestion._run_transaction``.  The in-process API is
trusted code, not a capability.

Exit codes: 0 ok, 2 input/dependency/provenance/codec/environment/configuration,
3 database, 4 unexpected (incl. output failure), 130 interrupted.  Errors are a single
fixed-label JSON line on stderr; never paths, arguments, environment values, exception
text, server messages or tracebacks.
"""

import functools
import hashlib
import json
import os
import re
import stat
import sys
import types

__all__ = ["apply_bundle", "main", "IngestFailure", "ApplyContext"]

RESULT_SCHEMA = "verified-quote-ingest-result/2"
ERROR_SCHEMA = "verified-quote-ingest-error/2"
AUDIT_RESULT_SCHEMA = "quote-provenance-audit/2"

AUDITOR_NAME = "provenance_audit_v2.py"
AUDITOR_SHA256 = "26208bbe3a3990d20d895d9f00130f4b8283e45bcb8d68a72825f75dcfc4848a"
AUDITOR_MAX_BYTES = 256 * 1024
_AUDITOR_MODULE_NAME = "provenance_audit_v2_pinned_for_verified_ingest_v2"
# Directory holding the pinned provenance_audit_v2.py (and, beside/below it, everything
# it pins).  Fixed at import time; tests may point it at a copy.
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))

MANIFEST_NAME = "manifest.json"
MODE_CAPTURE = "http-capture"
MODES = (MODE_CAPTURE,)
OBSERVATION_BASIS = "local-receive-clock"
ACCEPTED_STATUSES = ("applied", "already_applied")

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_DATABASE = 3
EXIT_UNEXPECTED = 4
EXIT_INTERRUPTED = 130
_FAILURE_EXITS = frozenset((EXIT_INPUT, EXIT_DATABASE, EXIT_UNEXPECTED, EXIT_INTERRUPTED))

_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_SQLSTATE_RE = re.compile(r"[0-9A-Z]{5}", re.ASCII)
_OPTIONS = (
    "--manifest",
    "--expected-manifest-sha256",
    "--expected-provenance-sha256",
    "--require-mode",
)
_CLAIM_KEYS = ("historical_availability_verified", "production_deployed",
               "source_authenticity_verified")

STAGES = frozenset(
    ("arguments", "dependencies", "manifest", "provenance", "universe", "twse", "tpex",
     "decode", "parse", "prepare", "environment", "connect", "submit", "output",
     "internal")
)
CODES = frozenset(
    ("usage_error", "hash_format_invalid", "file_unreadable", "file_not_regular",
     "file_too_large", "hash_mismatch", "json_invalid", "schema_invalid",
     "universe_invalid", "dependency_hash_mismatch", "dependency_load_failed",
     "utf8_invalid", "archive_rejected", "text_hash_mismatch", "parse_rejected",
     "report_mismatch", "no_selected_rows", "prepare_rejected", "mode_mismatch",
     "provenance_mismatch", "input_rejected", "env_missing",
     "connection_config_invalid", "connection_failed", "event_conflict",
     "event_conflict_event_id_reused", "event_conflict_stale_or_missing_parent",
     "schema_mismatch", "database_failure", "unexpected_result", "output_failed",
     "unexpected", "interrupted",
     # v2 auditor additions
     "decode_failed", "utf8_too_large", "wire_text_mismatch")
    + tuple("parse_" + c for c in (
        "input", "limit", "format", "header", "date",
        "row", "numeric", "duplicate", "truncated", "footer"))
    + tuple("archive_" + c for c in (
        "type", "size", "base64", "protocol", "frame",
        "opcode", "length", "memo", "terminator", "utf8"))
)

HELP_TEXT = (
    "usage: verified_ingest_v2.py apply --manifest PATH --expected-manifest-sha256 HEX "
    "--expected-provenance-sha256 HEX --require-mode http-capture\n"
    "Verify one seven-file v2 capture bundle (wire bytes bound to the retained text) with "
    "the hash-pinned provenance_audit_v2.py, then submit the verified in-memory event once "
    "(one connection attempt, no retry).\n"
    "Database settings only from POSTGRES_HOST, POSTGRES_PORT, POSTGRES_DB, "
    "POSTGRES_USER, POSTGRES_PASSWORD (read only after verification); PG* variables "
    "are removed from this process before connecting; no .env.\n"
    "The result reports provenance_sha256 and wire_text_binding_verified; the sidecar "
    "and wire hashes are not stored in the database; other "
    "writers are not constrained. Not a proof of authenticity.\n"
    "Exit: 0 ok, 2 input/dependency/provenance/codec/environment/configuration, "
    "3 database, 4 unexpected, 130 interrupted.\n"
)


# --------------------------------------------------------------------------
# Failure / context
# --------------------------------------------------------------------------


def _valid_sqlstate(value):
    if type(value) is str and _SQLSTATE_RE.fullmatch(value) is not None:
        return value
    return None


def _label(value, allowed, fallback):
    return value if type(value) is str and value in allowed else fallback


class IngestFailure(Exception):
    """Handled failure carrying only fixed labels (never input or messages).

    Attributes: ``stage``, ``code``, ``exit_code``, ``unknown`` (the database
    outcome may be unknown), ``sqlstate`` (None or 5 uppercase alnum) and
    ``provenance_checked_before_submit``.
    """

    def __init__(self, stage, code, exit_code=EXIT_INPUT, *, unknown=False, sqlstate=None):
        stage = _label(stage, STAGES, "internal")
        code = _label(code, CODES, "unexpected")
        if type(exit_code) is not int or exit_code not in _FAILURE_EXITS:
            exit_code = EXIT_UNEXPECTED
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.exit_code = exit_code
        self.unknown = unknown is True
        self.sqlstate = _valid_sqlstate(sqlstate)
        self.provenance_checked_before_submit = False


class ApplyContext:
    """Progress record shared with the pinned auditor and the pinned entry.

    ``command stage bundle entry codec`` are the auditor ``_Ctx`` fields;
    ``stage batches_completed db_started`` are the entry ``Context`` fields
    (``db_started`` is set by the pinned ``_ConnectionFactory``).  ``auditor`` is
    this tool's own pointer to the verified auditor module.
    """

    def __init__(self):
        self.command = None
        self.stage = "arguments"
        self.bundle = None
        self.entry = None
        self.codec = None
        self.batches_completed = 0
        self.db_started = False
        self.verification_complete = False
        self.auditor = None


def _is_fresh(ctx):
    return (
        ctx.stage == "arguments"
        and ctx.bundle is None
        and ctx.entry is None
        and ctx.codec is None
        and ctx.auditor is None
        and ctx.batches_completed == 0
        and ctx.db_started is False
        and ctx.verification_complete is False
    )


def _claims():
    return {key: False for key in _CLAIM_KEYS}


def _claims_exact_false(value):
    return (
        type(value) is dict
        and set(value) == set(_CLAIM_KEYS)
        and all(value[key] is False for key in _CLAIM_KEYS)
    )


def _is_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


# --------------------------------------------------------------------------
# Pinned provenance_audit_v2.py bootstrap
# --------------------------------------------------------------------------


def _read_auditor_bytes(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        fd = -1
    if fd < 0:
        raise IngestFailure("dependencies", "file_unreadable")
    code = None
    data = b""
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                code = "file_not_regular"
            elif info.st_size > AUDITOR_MAX_BYTES:
                code = "file_too_large"
            else:
                chunks, total = [], 0
                while total <= AUDITOR_MAX_BYTES:
                    chunk = os.read(fd, AUDITOR_MAX_BYTES + 1 - total)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > AUDITOR_MAX_BYTES:
                    code = "file_too_large"
                else:
                    data = b"".join(chunks)
        except OSError:
            code = "file_unreadable"
    finally:
        os.close(fd)
    if code is not None:
        raise IngestFailure("dependencies", code)
    return data


def _load_pinned_auditor():
    """Verify and execute the pinned provenance_audit_v2.py bytes as a fresh module."""
    path = os.path.join(SCRIPT_DIR, AUDITOR_NAME)
    raw = _read_auditor_bytes(path)
    if hashlib.sha256(raw).hexdigest() != AUDITOR_SHA256:
        raise IngestFailure("dependencies", "dependency_hash_mismatch")
    module = types.ModuleType(_AUDITOR_MODULE_NAME)
    module.__file__ = path  # the auditor derives its own SCRIPT_DIR from this
    failed = False
    try:
        exec(compile(raw, path, "exec", dont_inherit=True), module.__dict__)
    except Exception:
        failed = True
    if failed:
        raise IngestFailure("dependencies", "dependency_load_failed")
    failure_cls = getattr(module, "AuditFailure", None)
    if (
        not callable(getattr(module, "verify_bundle", None))
        or not isinstance(getattr(module, "VerifiedBundle", None), type)
        or not isinstance(failure_cls, type)
        or not issubclass(failure_cls, Exception)
    ):
        raise IngestFailure("dependencies", "dependency_load_failed")
    return module


# --------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------


def _validate_arguments(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                        required_mode):
    if (
        type(manifest_path) is not str
        or not manifest_path
        or "\x00" in manifest_path
        or os.path.basename(manifest_path) != MANIFEST_NAME
    ):
        raise IngestFailure("arguments", "usage_error")
    if type(required_mode) is not str or required_mode not in MODES:
        raise IngestFailure("arguments", "usage_error")
    if not _is_hex64(expected_manifest_sha256) or not _is_hex64(expected_provenance_sha256):
        raise IngestFailure("arguments", "hash_format_invalid")


def _check_verified(verified, auditor, ctx, expected_manifest_sha256,
                    expected_provenance_sha256, required_mode):
    """Shape check of the returned VerifiedBundle; reads nothing."""
    ok = type(verified) is auditor.VerifiedBundle
    if ok:
        entry = verified.entry
        result = verified.result
        prep = verified.prepared
        ok = (
            entry is not None
            and entry is ctx.entry
            and type(result) is dict
            and result.get("schema") == AUDIT_RESULT_SCHEMA
            and result.get("command") == "audit"
            and result.get("status") == "verified"
            and result.get("mode") == required_mode
            and type(result.get("observation_basis")) is str
            and result.get("observation_basis") == OBSERVATION_BASIS
            and _claims_exact_false(result.get("claims"))
            and result.get("manifest_sha256") == expected_manifest_sha256
            and result.get("provenance_sha256") == expected_provenance_sha256
            and result.get("provenance_consistency_verified") is True
            and result.get("wire_text_binding_verified") is True
            and result.get("request_bytes_verified") is False
            and result.get("database_write_enforced") is False
            and type(prep) is entry.Prepared
            and type(verified.dependencies) is entry.Dependencies
            and result.get("prepared") is prep.prepared
            and result.get("parser_report") is prep.report
        )
    if not ok:
        raise IngestFailure("internal", "unexpected_result", EXIT_UNEXPECTED)


def _apply(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
           required_mode, ctx):
    ctx.stage = "arguments"
    _validate_arguments(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                        required_mode)

    ctx.stage = "dependencies"
    auditor = ctx.auditor = _load_pinned_auditor()

    # The one and only read/parse/normalize/prepare of the bundle.  Same ctx object.
    verified = auditor.verify_bundle(manifest_path, expected_manifest_sha256,
                                     expected_provenance_sha256, required_mode, ctx)
    # From here on: no file open, parse, prepare_inputs, audit or run_apply.
    _check_verified(verified, auditor, ctx, expected_manifest_sha256,
                    expected_provenance_sha256, required_mode)
    ctx.verification_complete = True

    entry = verified.entry
    deps = verified.dependencies
    prep = verified.prepared

    ctx.stage = "environment"
    env = entry.read_postgres_env()
    entry._scrub_libpq_environment()
    factory = entry._ConnectionFactory(deps.ingestion, env, ctx)

    ctx.stage = "submit"
    receipt = entry._call_db(
        functools.partial(deps.receipts.submit_event, factory, prep.event, prep.rows),
        deps, factory, "submit",
    )
    status = receipt.get("status") if type(receipt) is dict else None
    if type(status) is not str or status not in ACCEPTED_STATUSES:
        raise IngestFailure("submit", "unexpected_result", EXIT_UNEXPECTED, unknown=True)

    vr = verified.result
    return {
        "schema": RESULT_SCHEMA,
        "command": "apply",
        "status": status,
        "mode": vr["mode"],
        "observation_basis": vr["observation_basis"],
        "manifest_sha256": vr["manifest_sha256"],
        "provenance_sha256": vr["provenance_sha256"],
        "request_sha256": vr["request_sha256"],
        "request_bytes_verified": False,
        "provenance_consistency_verified": True,
        "wire_text_binding_verified": True,
        "provenance_checked_before_submit": True,
        "prepared": prep.prepared,
        "parser_report": prep.report,
        "receipt": receipt,
        "claims": _claims(),
    }


def _instance_of(exc, module, name):
    if module is None:
        return False
    cls = getattr(module, name, None)
    return isinstance(cls, type) and issubclass(cls, BaseException) and isinstance(exc, cls)


def _codec_failure(exc, conservative):
    """Fixed-label mapping of a pinned-codec error that escaped the auditor (no echo)."""
    code = getattr(exc, "code", None)
    stage = getattr(exc, "stage", None)
    if type(code) is str and code in ("decode_failed", "utf8_too_large"):
        return IngestFailure("decode", code, EXIT_INPUT, unknown=conservative)
    if type(stage) is str and stage == "header":
        return IngestFailure("provenance", "schema_invalid", EXIT_INPUT, unknown=conservative)
    return IngestFailure("decode", "unexpected_result", EXIT_UNEXPECTED, unknown=conservative)


def _normalize(exc, ctx):
    """Map a pinned-module failure (or anything else) to an allowlisted IngestFailure."""
    conservative = ctx.db_started is True
    if _instance_of(exc, ctx.entry, "CliFailure"):
        # Preserve the pinned entry's own unknown/sqlstate decision.
        return IngestFailure(
            getattr(exc, "stage", None), getattr(exc, "code", None),
            getattr(exc, "exit_code", None),
            unknown=getattr(exc, "unknown", True) is True,
            sqlstate=getattr(exc, "sqlstate", None),
        )
    if _instance_of(exc, ctx.auditor, "AuditFailure") or _instance_of(
            exc, ctx.bundle, "BundleFailure"):
        return IngestFailure(
            getattr(exc, "stage", None), getattr(exc, "code", None),
            getattr(exc, "exit_code", None), unknown=conservative,
        )
    if _instance_of(exc, ctx.codec, "WireEncodingError"):
        return _codec_failure(exc, conservative)
    return IngestFailure(ctx.stage, "unexpected", EXIT_UNEXPECTED, unknown=conservative)


def apply_bundle(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                 required_mode, ctx=None):
    """Verify one v2 bundle, then submit its verified in-memory event exactly once.

    Returns the result dict.  Every ``Exception`` is raised as ``IngestFailure``
    (fixed labels only, no chained cause).  ``KeyboardInterrupt`` propagates
    unchanged; pass a fresh ``ApplyContext`` and read ``ctx.db_started`` to
    classify it.  ``ctx`` must be None or a fresh ``ApplyContext``.
    """
    if ctx is None:
        ctx = ApplyContext()
    elif type(ctx) is not ApplyContext or not _is_fresh(ctx):
        raise IngestFailure("arguments", "usage_error")
    ctx.command = "apply"
    failure = None
    try:
        return _apply(manifest_path, expected_manifest_sha256, expected_provenance_sha256,
                      required_mode, ctx)
    except IngestFailure as exc:
        failure = exc
    except Exception as exc:  # KeyboardInterrupt propagates
        failure = _normalize(exc, ctx)
    failure.provenance_checked_before_submit = ctx.verification_complete is True
    raise failure from None


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parse_args(args):
    """Return None for help, else the four values in fixed order.  Never echoes."""
    if len(args) == 1 and type(args[0]) is str and args[0] == "--help":
        return None
    usage = IngestFailure("arguments", "usage_error")
    if len(args) != 9 or type(args[0]) is not str or args[0] != "apply":
        raise usage
    values = {}
    for i in range(1, 9, 2):
        option, value = args[i], args[i + 1]
        if type(option) is not str or option not in _OPTIONS or option in values:
            raise usage
        if type(value) is not str:
            raise usage
        values[option] = value
    return tuple(values[option] for option in _OPTIONS)


def _report(ctx, failure):
    obj = {
        "schema": ERROR_SCHEMA,
        "status": "error",
        "command": "apply" if ctx.command == "apply" else None,
        "stage": failure.stage,
        "code": failure.code,
        "database_outcome_may_be_unknown": failure.unknown is True,
        "provenance_checked_before_submit": ctx.verification_complete is True,
        "sqlstate": failure.sqlstate,
    }
    try:
        sys.stderr.write(json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass  # the exit status still reports the failure
    return failure.exit_code


def main(argv=None):
    ctx = ApplyContext()
    try:
        args = sys.argv[1:] if argv is None else list(argv)
        if args and type(args[0]) is str and args[0] == "apply":
            ctx.command = "apply"
        parsed = _parse_args(args)
        if parsed is None:
            try:
                sys.stdout.write(HELP_TEXT)
                sys.stdout.flush()
            except (OSError, ValueError):
                return EXIT_UNEXPECTED
            return EXIT_OK
        result = apply_bundle(*parsed, ctx=ctx)

        # The submit has returned: the database may hold the event now, so any
        # output failure is reported with an unknown outcome (no rollback claim).
        ctx.stage = "output"
        line = None
        try:
            line = json.dumps(result, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")) + "\n"
        except (ValueError, TypeError, RecursionError):
            line = None
        if line is None:
            raise IngestFailure("output", "output_failed", EXIT_UNEXPECTED, unknown=True)
        write_failed = False
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            write_failed = True
        if write_failed:
            raise IngestFailure("output", "output_failed", EXIT_UNEXPECTED, unknown=True)
        return EXIT_OK
    except IngestFailure as failure:
        return _report(ctx, failure)
    except KeyboardInterrupt:
        return _report(ctx, IngestFailure(ctx.stage, "interrupted", EXIT_INTERRUPTED,
                                          unknown=ctx.db_started is True))
    except Exception:
        return _report(ctx, IngestFailure(ctx.stage, "unexpected", EXIT_UNEXPECTED,
                                          unknown=ctx.db_started is True))


if __name__ == "__main__":
    raise SystemExit(main())
