"""Tests for verified_ingest_v2.py (author-written; NOT executed by the author).

What is real here: the hash-pinned provenance_audit_v2.py (bootstrapped by
verified_ingest_v2 itself), wire_encoding.py (real codec), quote_bundle.py,
offline_ingest.py, the four pinned dependencies, the parser, the provenance and
wire/text checks, entry.read_postgres_env, entry._scrub_libpq_environment,
entry._ConnectionFactory, entry._call_db with its error classifier,
receipts.prepare_event and ingestion._run_transaction.  Fixtures are small
hand-built seven-file bundles written by this file (no import of the reference test
modules); the tests depend on production pinned files only.

What is SIMULATED: after verification returns, two adapters of the freshly loaded
dependency modules are replaced - ``ingestion.connect_from_env`` (returns a fake
connection object) and ``receipts.submit_event`` (validates the in-memory event with
the real ``prepare_event``, then runs the real ``ingestion._run_transaction`` around a
scripted outcome).  The fake connection only counts commit/rollback/close calls and
the fake store only compares payload digests.  No PostgreSQL, SQL, network or
subprocess is used, so these tests do NOT prove real transaction semantics or real
same-event replay; Codex validates those separately against a disposable PostgreSQL.

Observation hooks wrap pinned functions (recording calls, unchanged behaviour) unless a
test explicitly says it injects a failure.  ``unittest.TestCase.fail`` is inherited and
never overridden.  All http-capture timestamps are SIMULATED values, not real captures.
"""

import collections
import contextlib
import copy
import hashlib
import io
import json
import os
import pathlib
import shutil
import socket
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

import verified_ingest_v2 as vi

CAPTURE = "http-capture"
REPLAY = "archived-replay"
MIB = 1024 * 1024
BOM = b"\xef\xbb\xbf"

TWSE_TEXT = (
    "114年01月02日 價格指數(臺灣證券交易所)\n"
    '"證券代號","證券名稱","成交股數","成交筆數","成交金額","開盤價","最高價","最低價",'
    '"收盤價","漲跌(+/-)","漲跌價差","最後揭示買價","最後揭示買量","最後揭示賣價",'
    '"最後揭示賣量","本益比",""\n'
    '"2330","TSMC","1,000","10","600,000","600.00","610.00","595.00","605.00","+","5.00",'
    '"604.00","1","605.00","2","20.0",""\n'
    '"備註:"\n'
    '"漲跌(+/-)欄位符號說明:+/-/X表示漲/跌/不比價"\n'
    '"當證券代號為認購(售)權證及認股權憑證時 說明"\n'
    '"除境外指數股票型基金及外國股票第二上市外 說明"\n'
    '"本統計資訊含一般、零股、盤後定價、鉅額交易 說明"\n'
)
_TPEX_HEADER = (
    '"代號","名稱","收盤","漲跌","開盤","最高","最低","均價","成交股數","成交金額(元)",'
    '"成交筆數","最後買價","最後買量(千股)","最後賣價","最後賣量(千股)","發行股數",'
    '"次日參考價","次日漲停價","次日跌停價"\n'
)
TPEX_TEXT = (
    '"上櫃股票行情(含等價、零股、盤後、鉅額交易)"\n'
    '"資料日期:114/01/02"\n'
    + _TPEX_HEADER
    + '"6488","ABC","100.00","+1.00","99.00","101.00","98.00","99.50","2,000","199,000",'
    '"20","99.80","1","100.00","2","1,000,000","100.00","110.00","90.00"\n'
    '"管理股票"\n'
    + _TPEX_HEADER
    + '"註：ETF證券代號第六碼為K、C者，說明"\n'
    '"上櫃家數","1",""\n"總成交金額","199,000",""\n"總成交股數","2,000",""\n"總成交筆數","20",""\n'
)
UNIVERSE_RAW = b'[ "2330",\r\n  "6488" ]\r\n'
EVENT_ID = "11111111-1111-4111-8111-111111111111"
REQUEST_SHA = "ab" * 32  # format only; request bytes are never available

SIMULATED_TWSE_START = "2026-01-01T00:00:00.000000Z"
SIMULATED_TWSE_DONE = "2026-01-01T00:00:01.000000Z"
SIMULATED_TPEX_START = "2026-01-01T00:00:02.000000Z"
SIMULATED_TPEX_DONE = "2026-01-01T00:00:03.000000Z"

CLAIM_KEYS = ("historical_availability_verified", "source_authenticity_verified",
              "production_deployed")

SECRET = "S3cret-Sentinel-9f2c"
SECRET_ARG = "SECRET-ARG-77d1"
GOOD_ENV = {
    "POSTGRES_HOST": "db.invalid",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "stockdb",
    "POSTGRES_USER": "ingest",
    "POSTGRES_PASSWORD": SECRET,
}
POISON_ENV = {
    "PGHOST": "poison-host",
    "PGPASSWORD": SECRET + "-pg",
    "PGOPTIONS": "-c poison=1",
    "PGSERVICEFILE": "/nonexistent/poison",
    "DATABASE_URL": "postgresql://u:%s@poison/db" % SECRET,
}

RESULT_KEYS = {
    "schema", "command", "status", "mode", "observation_basis", "manifest_sha256",
    "provenance_sha256", "request_sha256", "request_bytes_verified",
    "provenance_consistency_verified", "wire_text_binding_verified",
    "provenance_checked_before_submit", "prepared", "parser_report", "receipt", "claims",
}
ERROR_KEYS = {
    "schema", "status", "command", "stage", "code", "database_outcome_may_be_unknown",
    "provenance_checked_before_submit", "sqlstate",
}
PINNED_FILES = (
    ("provenance_audit_v2.py",), ("wire_encoding.py",), ("quote_bundle.py",),
    ("offline_ingest.py",),
    ("dependencies", "archive.py"), ("dependencies", "quotes.py"),
    ("dependencies", "ingestion.py"), ("dependencies", "receipts.py"),
)
DB_EVENTS = ("env", "scrub", "factory", "call_db", "connect", "submit")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canon(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=True, indent=2,
                       allow_nan=False) + "\n").encode("ascii")


def read_bytes(path):
    return pathlib.Path(path).read_bytes()


def snapshot(root):
    result = {}
    for base, dirs, files in os.walk(root):
        for name in sorted(dirs + files):
            path = os.path.join(base, name)
            info = os.lstat(path)
            data = read_bytes(path) if stat.S_ISREG(info.st_mode) else None
            result[os.path.relpath(path, root)] = (info.st_mode, info.st_mtime_ns, data)
    return result


def put(*path_and_value):
    *path, value = path_and_value

    def f(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return f


# --------------------------------------------------------------------------
# Fixture bundle (seven files, built independently of the code under test)
# --------------------------------------------------------------------------

Spec = collections.namedtuple("Spec", "header wire text mime charset codec")


def make_spec(kind, text):
    if isinstance(kind, Spec):
        return kind
    utf8 = text.encode("utf-8")
    if kind == "utf8":
        return Spec("text/csv; charset=utf-8", utf8, utf8, "text/csv", "utf-8", "utf-8")
    if kind == "noparam":  # missing charset means UTF-8; the record charset is null
        return Spec("text/csv", utf8, utf8, "text/csv", None, "utf-8")
    if kind == "alias":  # alias spelling of the same UTF-8 wire; canonical record values
        return Spec('Text/CSV ; CharSet = "UTF8"', utf8, utf8, "text/csv", "utf-8", "utf-8")
    if kind == "ms950":
        return Spec("text/csv; charset=ms950", text.encode("cp950"), utf8,
                    "text/csv", "ms950", "cp950")
    if kind == "bom":  # the BOM is neither stripped from wire nor from text
        return Spec("text/csv; charset=utf-8", BOM + utf8, BOM + utf8,
                    "text/csv", "utf-8", "utf-8")
    raise AssertionError(kind)


class Workspace:
    def __init__(self, root, name, twse="utf8", tpex="utf8", source_date="2025-01-02",
                 twse_text=TWSE_TEXT, tpex_text=TPEX_TEXT):
        self.dir = os.path.join(root, name)
        os.mkdir(self.dir)
        self.mode = CAPTURE
        self.source_date = source_date
        self.observed_at = SIMULATED_TPEX_DONE
        self.specs = {"twse": make_spec(twse, twse_text), "tpex": make_spec(tpex, tpex_text)}

    def base_manifest(self):
        return {
            "schema": "offline-quote-input/1",
            "event": {"event_id": EVENT_ID, "source_date": self.source_date, "revision": 1,
                      "parent_event_id": None, "observed_at": self.observed_at},
            "universe": {"path": "universe.json", "sha256": sha(UNIVERSE_RAW)},
            "markets": {m: {"path": m + ".txt", "encoding": "utf8",
                            "sha256": sha(s.text), "text_sha256": sha(s.text)}
                        for m, s in self.specs.items()},
        }

    def record(self, market, started, completed):
        date = self.source_date
        url = (
            "https://www.twse.com.tw/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date="
            + date.replace("-", "")
            if market == "twse" else
            "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date="
            + date.replace("-", "/")
        )
        s = self.specs[market]
        return {
            "profile": ("twse-csv-mi-index/2" if market == "twse"
                        else "tpex-csv-daily-quotes/2"),
            "url": url, "started_at": started, "completed_at": completed,
            "elapsed_ns": 123456789, "status": 200,
            "content_type_header": s.header, "content_type": s.mime, "charset": s.charset,
            "codec": s.codec,
            "wire_path": market + ".http.bin", "wire_sha256": sha(s.wire),
            "wire_bytes": len(s.wire),
            "text_path": market + ".txt", "text_sha256": sha(s.text),
            "text_bytes": len(s.text),
        }

    def base_provenance(self, manifest_sha):
        return {
            "schema": "quote-capture-provenance/2", "mode": CAPTURE,
            "observation_basis": "local-receive-clock",
            "request_sha256": REQUEST_SHA, "manifest_sha256": manifest_sha,
            "original_published_at": None,
            "markets": {
                "twse": self.record("twse", SIMULATED_TWSE_START, SIMULATED_TWSE_DONE),
                "tpex": self.record("tpex", SIMULATED_TPEX_START, SIMULATED_TPEX_DONE),
            },
            "claims": {k: False for k in CLAIM_KEYS},
        }

    def write(self, mutate_prov=None, mutate_manifest=None):
        manifest = self.base_manifest()
        if mutate_manifest is not None:
            mutate_manifest(manifest)
        self.manifest_bytes = canon(manifest)
        self.manifest_sha = sha(self.manifest_bytes)
        prov = self.base_provenance(self.manifest_sha)
        if mutate_prov is not None:
            mutate_prov(prov)
        self.prov = prov
        self.prov_bytes = canon(prov)
        self.prov_sha = sha(self.prov_bytes)
        files = {
            "universe.json": UNIVERSE_RAW,
            "twse.http.bin": self.specs["twse"].wire,
            "tpex.http.bin": self.specs["tpex"].wire,
            "twse.txt": self.specs["twse"].text,
            "tpex.txt": self.specs["tpex"].text,
            "provenance.json": self.prov_bytes,
            "manifest.json": self.manifest_bytes,
        }
        for name, data in files.items():
            with open(os.path.join(self.dir, name), "wb") as fh:
                fh.write(data)
        self.manifest_path = os.path.join(self.dir, "manifest.json")
        return self

    def path(self, name):
        return os.path.join(self.dir, name)

    def args(self, mode=None, manifest_sha=None, prov_sha=None):
        return (self.manifest_path,
                self.manifest_sha if manifest_sha is None else manifest_sha,
                self.prov_sha if prov_sha is None else prov_sha,
                self.mode if mode is None else mode)

    def cli(self, mode=None, manifest_sha=None, prov_sha=None):
        path, msha, psha, m = self.args(mode, manifest_sha, prov_sha)
        return ["apply", "--manifest", path, "--expected-manifest-sha256", msha,
                "--expected-provenance-sha256", psha, "--require-mode", m]


# --------------------------------------------------------------------------
# SIMULATED database adapters (not PostgreSQL)
# --------------------------------------------------------------------------


class FakePgError(Exception):
    """Stands in for a driver error carrying ``pgcode``; message holds the secret."""

    def __init__(self, pgcode):
        super().__init__("server said: password=%s detail" % SECRET)
        self.pgcode = pgcode


class FakeCursor:
    def __init__(self):
        self.executed = 0
        self.closed = 0

    def execute(self, query, params=None):
        self.executed += 1

    def close(self):
        self.closed += 1


class FakeConn:
    def __init__(self, db):
        self.db = db
        self.autocommit = True
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
        self.cursors = []

    def cursor(self):
        cursor = FakeCursor()
        self.cursors.append(cursor)
        return cursor

    def commit(self):
        self.commits += 1
        self.db.events.append("commit")
        if self.db.commit_error is not None:
            raise self.db.commit_error

    def rollback(self):
        self.rollbacks += 1
        self.db.events.append("rollback")

    def close(self):
        self.closed += 1
        self.db.events.append("close")


class FakeDB:
    """SIMULATED connect/submit adapters installed on the verified dependency modules."""

    def __init__(self, test, outcome="apply", real_connect=False):
        self.test = test
        self.outcome = outcome
        self.real_connect = real_connect
        self.events = []
        self.store = {}
        self.connect_calls = []
        self.submit_calls = []
        self.described = []
        self.conns = []
        self.commit_error = None
        self.real_psycopg2_calls = []
        self.deps = None

    def install(self, vb):
        deps = self.deps = vb.dependencies
        # Never reach a real server, even if a test is mis-specified.
        patcher = mock.patch.object(deps.ingestion.psycopg2, "connect", self._no_real_connect)
        patcher.start()
        self.test.addCleanup(patcher.stop)
        if self.real_connect:
            real = deps.ingestion.connect_from_env

            def counting(env, **kwargs):
                self.connect_calls.append((dict(env), dict(kwargs)))
                self.events.append("connect")
                return real(env, **kwargs)
            deps.ingestion.connect_from_env = counting
        else:
            deps.ingestion.connect_from_env = self.connect_from_env
        deps.receipts.submit_event = self.submit_event

    def _no_real_connect(self, *a, **k):
        self.real_psycopg2_calls.append(1)
        raise AssertionError("real psycopg2.connect reached")

    def connect_from_env(self, env, *, attempts=3, delay=0.1, connect_fn=None, sleep_fn=None):
        self.connect_calls.append((dict(env), {"attempts": attempts, "delay": delay}))
        self.events.append("connect")
        if self.outcome == "connect_fail":
            raise self.deps.ingestion.ConnectionFailure("simulated " + SECRET)
        if self.outcome == "connect_interrupt":
            raise KeyboardInterrupt
        conn = FakeConn(self)
        self.conns.append(conn)
        return conn

    def submit_event(self, connect, event, rows):
        self.submit_calls.append((connect, event, rows))
        self.events.append("submit")
        deps = self.deps
        described = deps.receipts.prepare_event(event, rows)  # pure; no I/O
        self.described.append(copy.deepcopy(described))

        def work(cursor):
            return self._work(described)
        return deps.ingestion._run_transaction(connect, work)

    def _work(self, described):
        receipts = self.deps.receipts
        o = self.outcome
        if o == "conflict_reused":
            raise receipts.EventConflict("event_id_reused")
        if o == "conflict_parent":
            raise receipts.EventConflict("stale_or_missing_parent")
        if o == "schema":
            raise receipts.SchemaMismatch(None, "simulated " + SECRET)
        if o == "ingestion_schema":
            raise self.deps.ingestion.SchemaMismatch("t", "simulated " + SECRET)
        if type(o) is tuple and o[0] == "db_error":
            raise FakePgError(o[1])
        if o == "interrupt":
            raise KeyboardInterrupt
        if type(o) is tuple and o[0] == "return":
            return copy.deepcopy(o[1])
        receipt = self._receipt(described)
        if o == "nan_receipt":
            receipt["simulated_extra"] = float("nan")
        return receipt

    def _receipt(self, described):
        meta = described["metadata"]
        eid = meta["event_id"]
        if eid in self.store:
            if self.store[eid] != described["payload_sha256"]:
                raise self.deps.receipts.EventConflict("event_id_reused")
            status, changed = "already_applied", 0
        else:
            self.store[eid] = described["payload_sha256"]
            status, changed = "applied", described["submitted"]
        return {
            "status": status, "event_id": eid, "source_date": meta["source_date"],
            "revision": meta["revision"], "payload_sha256": described["payload_sha256"],
            "submitted": described["submitted"], "changed": changed,
            "original_changed": described["submitted"], "head_event_id": eid,
            "head_revision": meta["revision"], "is_current_head": True,
        }


# --------------------------------------------------------------------------
# Observation harness around the real bootstrap
# --------------------------------------------------------------------------


class Harness:
    """Wraps the real auditor loader; patches only observe unless told otherwise."""

    def __init__(self, db=None, after_verify=None, env_effect=None, codec_hook=None):
        self.real_loader = vi._load_pinned_auditor
        self.db = db
        self.events = db.events if db is not None else []
        self.after_verify = after_verify
        self.env_effect = env_effect
        self.codec_hook = codec_hook
        self.verify_calls = []
        self.factories = []
        self.auditor = None
        self.codec = None
        self.vb = None
        self.snapshot = None

    def patch(self):
        return mock.patch.object(vi, "_load_pinned_auditor", self.loader)

    def _rec(self, name, fn):
        def wrapper(*a, **k):
            self.events.append(name)
            return fn(*a, **k)
        return wrapper

    def _forbidden(self, name):
        def wrapper(*a, **k):
            self.events.append("forbidden:" + name)
            raise AssertionError("forbidden call " + name)
        return wrapper

    def _wrap_entry(self, entry):
        orig_read = entry.read_bounded_file

        def read(path, limit, stage):
            self.events.append("read:" + os.path.basename(path))
            return orig_read(path, limit, stage)
        entry.read_bounded_file = read
        entry.strict_json_loads = self._rec("json", entry.strict_json_loads)
        entry.load_pinned_dependencies = self._rec("deps", entry.load_pinned_dependencies)
        entry.prepare_inputs = self._rec("prepare", entry.prepare_inputs)

        orig_env = entry.read_postgres_env

        def env(*a, **k):
            self.events.append("env")
            if self.env_effect is not None:
                raise self.env_effect  # explicit failure injection
            return orig_env(*a, **k)
        entry.read_postgres_env = env
        entry._scrub_libpq_environment = self._rec("scrub", entry._scrub_libpq_environment)
        orig_factory = entry._ConnectionFactory

        def factory(*a, **k):
            self.events.append("factory")
            made = orig_factory(*a, **k)
            self.factories.append(made)
            return made
        entry._ConnectionFactory = factory
        entry._call_db = self._rec("call_db", entry._call_db)
        for name in ("run_apply", "run_inspect", "run_init", "load_manifest_inputs"):
            setattr(entry, name, self._forbidden(name))

    def loader(self):
        auditor = self.real_loader()
        self.auditor = auditor
        self.events.append("auditor")
        real_bundle_loader = auditor._load_bundle
        real_codec_loader = auditor._load_wire_codec
        real_verify = auditor.verify_bundle

        def bundle_loader():
            bundle = real_bundle_loader()
            real_load_entry = bundle.load_entry

            def load_entry():
                entry = real_load_entry()
                self.events.append("entry")
                self._wrap_entry(entry)
                return entry
            bundle.load_entry = load_entry
            return bundle
        auditor._load_bundle = bundle_loader

        def codec_loader():
            codec = real_codec_loader()
            self.codec = codec
            self.events.append("wire")
            orig = codec.normalize_body

            def normalize(wire, header):
                self.events.append("normalize")
                return orig(wire, header)
            codec.normalize_body = normalize
            if self.codec_hook is not None:
                self.codec_hook(codec)  # explicit failure injection only
            return codec
        auditor._load_wire_codec = codec_loader

        def verify(*args, **kwargs):
            ctx = args[4] if len(args) > 4 else kwargs.get("ctx")
            self.verify_calls.append({
                "ctx": ctx,
                "verification_complete": getattr(ctx, "verification_complete", None),
                "db_started": getattr(ctx, "db_started", None),
            })
            self.events.append("verify")
            vb = real_verify(*args, **kwargs)
            self.events.append("verified")
            self.vb = vb
            self.snapshot = repr(copy.deepcopy((vb.prepared.event, vb.prepared.rows)))
            if self.db is not None:
                self.db.install(vb)
            if self.after_verify is not None:
                self.after_verify(vb)
            return vb
        auditor.verify_bundle = verify
        return auditor


class BadStream:
    def __init__(self, exc):
        self.exc = exc

    def write(self, _text):
        raise self.exc

    def flush(self):
        raise self.exc


def run_main(argv, stdout=None):
    out, err = io.StringIO(), io.StringIO()
    target = out if stdout is None else stdout
    with contextlib.redirect_stdout(target), contextlib.redirect_stderr(err):
        code = vi.main(argv)
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="viv2-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.count = 0
        env = dict(GOOD_ENV)
        env.update(POISON_ENV)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ws(self, **kw):
        self.count += 1
        return Workspace(self.tmp, "w%d" % self.count, **kw)

    def run_cli(self, argv, db=None, after_verify=None, env_effect=None, stdout=None,
                codec_hook=None):
        harness = Harness(db, after_verify, env_effect, codec_hook)
        with harness.patch():
            result = run_main(argv, stdout)
        return harness, result

    def assert_clean_text(self, text):
        for needle in (SECRET, SECRET_ARG, "Traceback", "simulated", "server said",
                       "poison", self.tmp):
            self.assertNotIn(needle, text)

    def assert_ok(self, result):
        code, out, err = result
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(out.count("\n"), 1)
        self.assert_clean_text(out)
        doc = json.loads(out)
        self.assertEqual(set(doc), RESULT_KEYS)
        return doc

    def assert_failure(self, result, exit_code, stage, code, unknown, checked,
                       sqlstate=None, command="apply"):
        rc, out, err = result
        self.assertEqual(rc, exit_code, err)
        self.assertEqual(out, "")
        self.assertEqual(err.count("\n"), 1, err)
        self.assertTrue(err.endswith("\n"))
        self.assert_clean_text(err)
        doc = json.loads(err)
        self.assertEqual(set(doc), ERROR_KEYS)
        self.assertEqual(doc["schema"], "verified-quote-ingest-error/2")
        self.assertEqual(doc["status"], "error")
        self.assertEqual(doc["command"], command)
        self.assertEqual((doc["stage"], doc["code"]), (stage, code))
        self.assertIs(doc["database_outcome_may_be_unknown"], unknown)
        self.assertIs(doc["provenance_checked_before_submit"], checked)
        self.assertEqual(doc["sqlstate"], sqlstate)
        return doc

    def assert_env_untouched(self):
        for key, value in POISON_ENV.items():
            self.assertEqual(os.environ.get(key), value)

    def assert_no_db_events(self, harness, db):
        for name in DB_EVENTS:
            self.assertNotIn(name, harness.events)
        self.assertEqual(db.connect_calls, [])
        self.assertEqual(db.submit_calls, [])
        self.assertEqual(harness.factories, [])

    def copy_runtime(self, name):
        dst = os.path.join(self.tmp, name)
        os.mkdir(dst)
        os.mkdir(os.path.join(dst, "dependencies"))
        for parts in PINNED_FILES:
            shutil.copy(os.path.join(vi.SCRIPT_DIR, *parts), os.path.join(dst, *parts))
        return dst

    def reference(self, ws):
        """Independent call of the real pinned auditor (no DB) for comparison."""
        auditor = vi._load_pinned_auditor()
        return auditor.verify_bundle(*ws.args()).result


class TestHelperSanity(Base):
    def test_fail_is_not_overridden(self):
        self.assertIs(Base.fail, unittest.TestCase.fail)
        self.assertIs(type(self).fail, unittest.TestCase.fail)

    def test_fixtures_are_what_the_tests_assume(self):
        self.assertEqual(TWSE_TEXT.encode("cp950").decode("cp950"), TWSE_TEXT)
        self.assertEqual(TPEX_TEXT.encode("cp950").decode("cp950"), TPEX_TEXT)
        self.assertNotEqual(TWSE_TEXT.encode("cp950"), TWSE_TEXT.encode("utf-8"))


# --------------------------------------------------------------------------
# Success paths (SIMULATED database)
# --------------------------------------------------------------------------


class SuccessTests(Base):
    def check_result(self, ws, res, status, reference):
        self.assertEqual(res["schema"], "verified-quote-ingest-result/2")
        self.assertEqual((res["command"], res["status"]), ("apply", status))
        self.assertEqual(res["mode"], CAPTURE)
        self.assertEqual(res["observation_basis"], "local-receive-clock")
        self.assertEqual(res["manifest_sha256"], ws.manifest_sha)
        self.assertEqual(res["provenance_sha256"], ws.prov_sha)
        self.assertEqual(res["request_sha256"], REQUEST_SHA)
        self.assertIs(res["request_bytes_verified"], False)
        self.assertIs(res["provenance_consistency_verified"], True)
        self.assertIs(res["wire_text_binding_verified"], True)
        self.assertIs(res["provenance_checked_before_submit"], True)
        self.assertNotIn("database_write_enforced", res)
        self.assertEqual(res["claims"], {k: False for k in CLAIM_KEYS})
        for key in CLAIM_KEYS:
            self.assertIs(res["claims"][key], False)
        self.assertEqual(res["prepared"], reference["prepared"])
        self.assertEqual(res["parser_report"], reference["parser_report"])
        self.assertEqual(res["receipt"]["status"], status)
        self.assertEqual(res["receipt"]["payload_sha256"], reference["prepared"]["payload_sha256"])

    def test_utf8_ms950_and_mixed_apply_then_replay(self):
        for twse, tpex in (("utf8", "utf8"), ("ms950", "ms950"), ("utf8", "ms950"),
                           ("ms950", "utf8"), ("noparam", "alias")):
            with self.subTest((twse, tpex)):
                ws = self.ws(twse=twse, tpex=tpex).write()
                reference = self.reference(ws)
                db = FakeDB(self)
                _, first = self.run_cli(ws.cli(), db=db)
                first = self.assert_ok(first)
                self.check_result(ws, first, "applied", reference)
                self.assertEqual(first["receipt"]["changed"], 2)
                _, second = self.run_cli(ws.cli(), db=db)
                second = self.assert_ok(second)
                self.check_result(ws, second, "already_applied", reference)
                self.assertEqual(second["receipt"]["changed"], 0)
                for key in ("prepared", "parser_report", "manifest_sha256",
                            "provenance_sha256", "request_sha256", "claims"):
                    self.assertEqual(first[key], second[key])
                self.assertEqual(len(db.conns), 2)
                for conn in db.conns:
                    self.assertEqual((conn.commits, conn.rollbacks, conn.closed), (1, 0, 1))
                    self.assertIs(conn.autocommit, False)

    def test_api_returns_result_and_uses_given_context(self):
        ws = self.ws().write()
        db = FakeDB(self)
        harness = Harness(db)
        ctx = vi.ApplyContext()
        self.assertIs(ctx.verification_complete, False)
        self.assertIs(ctx.db_started, False)
        self.assertIsNone(ctx.codec)
        with harness.patch():
            res = vi.apply_bundle(*ws.args(), ctx=ctx)
        self.assertEqual(set(res), RESULT_KEYS)
        self.assertEqual(res["status"], "applied")
        self.assertEqual(len(harness.verify_calls), 1)
        self.assertIs(harness.verify_calls[0]["ctx"], ctx)
        self.assertIs(harness.verify_calls[0]["verification_complete"], False)
        self.assertIs(harness.verify_calls[0]["db_started"], False)
        self.assertIs(ctx.verification_complete, True)
        self.assertIs(ctx.db_started, True)
        self.assertIs(ctx.auditor, harness.auditor)
        self.assertIs(ctx.entry, harness.vb.entry)
        self.assertIs(ctx.codec, harness.codec)  # the auditor filled the new field
        self.assertIsNotNone(ctx.codec)
        self.assertIsNotNone(ctx.bundle)
        self.assertEqual(ctx.command, "apply")
        self.assertIs(res["prepared"], harness.vb.prepared.prepared)
        self.assertIs(res["parser_report"], harness.vb.prepared.report)

    def test_api_default_context_works(self):
        ws = self.ws().write()
        harness = Harness(FakeDB(self))
        with harness.patch():
            res = vi.apply_bundle(*ws.args())
        self.assertEqual(res["status"], "applied")
        self.assertIsInstance(harness.verify_calls[0]["ctx"], vi.ApplyContext)


# --------------------------------------------------------------------------
# Receipt identity vs wire/provenance metadata (SIMULATED DB only describes)
# --------------------------------------------------------------------------


class IdentityTests(Base):
    def apply_ws(self, ws, db):
        harness, result = self.run_cli(ws.cli(), db=db)
        return harness, result

    def test_same_text_and_event_metadata_with_different_wire_metadata_is_same_event(self):
        # Different raw wire bytes / headers / provenance, identical normalized text and
        # identical event metadata -> identical prepared event, rows and payload digest.
        variants = (("utf8", "utf8"), ("ms950", "utf8"), ("alias", "ms950"),
                    ("noparam", "noparam"))
        workspaces = [self.ws(twse=a, tpex=b).write() for a, b in variants]
        self.assertEqual(len({w.prov_sha for w in workspaces}), len(variants))
        self.assertEqual(len({w.manifest_sha for w in workspaces}), 1)
        db = FakeDB(self)
        results, vbs = [], []
        for ws in workspaces:
            harness, result = self.apply_ws(ws, db)
            results.append(self.assert_ok(result))
            vbs.append(harness.vb)
        for res, vb in zip(results[1:], vbs[1:]):
            self.assertEqual(vb.prepared.event, vbs[0].prepared.event)
            self.assertEqual(vb.prepared.rows, vbs[0].prepared.rows)
            self.assertEqual(res["prepared"], results[0]["prepared"])
            self.assertEqual(res["receipt"]["payload_sha256"],
                             results[0]["receipt"]["payload_sha256"])
        self.assertEqual([r["status"] for r in results],
                         ["applied"] + ["already_applied"] * (len(variants) - 1))
        # The sidecar hash differs, but the receipt does not carry it.
        self.assertEqual(len({r["provenance_sha256"] for r in results}), len(variants))
        for res in results:
            self.assertNotIn(res["provenance_sha256"], json.dumps(res["receipt"]))
        # SIMULATED store only; real replay behaviour is verified by Codex against PG.

    def test_bom_changes_text_hash_and_receipt_metadata_even_with_equal_rows(self):
        base_ws = self.ws().write()
        bom_ws = self.ws(tpex="bom").write()
        self.assertEqual(bom_ws.specs["tpex"].text, BOM + base_ws.specs["tpex"].text)
        db = FakeDB(self)
        base_h, base = self.apply_ws(base_ws, db)
        self.assert_ok(base)
        bom_h, bom = self.apply_ws(bom_ws, db)
        # Same event_id, different retained text -> different payload -> conflict.
        self.assert_failure(bom, 3, "submit", "event_conflict_event_id_reused",
                            unknown=False, checked=True)
        self.assertEqual(bom_h.vb.prepared.rows, base_h.vb.prepared.rows)
        self.assertNotEqual(bom_h.vb.prepared.event["tpex_sha256"],
                            base_h.vb.prepared.event["tpex_sha256"])
        self.assertNotEqual(bom_h.vb.result["prepared"]["payload_sha256"],
                            base_h.vb.result["prepared"]["payload_sha256"])
        self.assertEqual(bom_h.vb.result["prepared"]["submitted"],
                         base_h.vb.result["prepared"]["submitted"])

    def test_text_that_differs_in_newlines_is_a_different_event_payload(self):
        crlf_text = TWSE_TEXT.replace("\n", "\r\n")
        base_ws = self.ws().write()
        crlf_ws = self.ws(twse="utf8", twse_text=crlf_text).write()
        self.assertNotEqual(sha(crlf_text.encode()), sha(TWSE_TEXT.encode()))
        # Fresh simulated store per run, so no same-event conflict is involved.
        base_h, base_result = self.apply_ws(base_ws, FakeDB(self))
        base = self.assert_ok(base_result)
        crlf_h, crlf_result = self.apply_ws(crlf_ws, FakeDB(self))
        crlf = self.assert_ok(crlf_result)  # the parser supports CRLF: success required
        self.assertEqual(crlf_h.vb.prepared.rows, base_h.vb.prepared.rows)
        self.assertNotEqual(crlf_h.vb.prepared.event["twse_sha256"],
                            base_h.vb.prepared.event["twse_sha256"])
        self.assertNotEqual(crlf["receipt"]["payload_sha256"],
                            base["receipt"]["payload_sha256"])
        self.assertNotEqual(crlf["prepared"]["payload_sha256"],
                            base["prepared"]["payload_sha256"])

    def test_legacy_utf8_source_vs_new_ms950_source_same_text_is_same_event_only_if_text_equal(self):
        # A new MS950 capture whose decoded text equals the old UTF-8 text is the same
        # event; a capture whose decoded text differs (here: BOM) is not.
        old = self.ws(twse="utf8", tpex="utf8").write()
        same = self.ws(twse="ms950", tpex="ms950").write()
        differing = self.ws(twse="ms950", tpex="bom").write()
        db = FakeDB(self)
        self.assert_ok(self.apply_ws(old, db)[1])
        res = self.assert_ok(self.apply_ws(same, db)[1])
        self.assertEqual(res["status"], "already_applied")
        _, result = self.apply_ws(differing, db)
        self.assert_failure(result, 3, "submit", "event_conflict_event_id_reused",
                            unknown=False, checked=True)


# --------------------------------------------------------------------------
# Ordering, single verification and retained payload
# --------------------------------------------------------------------------


class SequenceTests(Base):
    INPUTS = ("read:manifest.json", "read:provenance.json", "read:universe.json",
              "read:twse.http.bin", "read:tpex.http.bin", "read:twse.txt", "read:tpex.txt")
    DEPENDENCY_READS = ("read:archive.py", "read:quotes.py", "read:ingestion.py",
                        "read:receipts.py")

    def test_verify_once_then_env_connect_submit_in_order(self):
        for kinds in (("utf8", "utf8"), ("ms950", "bom")):
            with self.subTest(kinds):
                ws = self.ws(twse=kinds[0], tpex=kinds[1]).write()
                db = FakeDB(self)
                harness, result = self.run_cli(ws.cli(), db=db)
                self.assert_ok(result)
                ev = harness.events
                self.assertEqual(len(harness.verify_calls), 1)
                self.assertIsInstance(harness.verify_calls[0]["ctx"], vi.ApplyContext)
                for name in ("auditor", "wire", "entry", "deps", "verify", "verified",
                             "prepare", "env", "scrub", "factory", "call_db", "submit",
                             "connect", "commit", "close"):
                    self.assertEqual(ev.count(name), 1, (name, ev))
                self.assertEqual(ev.count("normalize"), 2)  # once per market
                for name in self.INPUTS + self.DEPENDENCY_READS:
                    self.assertEqual(ev.count(name), 1, (name, ev))
                reads = [e for e in ev if e.startswith("read:")]
                self.assertEqual(set(reads), set(self.INPUTS + self.DEPENDENCY_READS))
                self.assertFalse([e for e in ev if e.startswith("forbidden:")])
                verified = ev.index("verified")
                last_read = max(i for i, e in enumerate(ev) if e.startswith("read:"))
                last_json = max(i for i, e in enumerate(ev) if e == "json")
                last_norm = max(i for i, e in enumerate(ev) if e == "normalize")
                self.assertLess(last_read, last_norm)
                self.assertLess(last_json, verified)
                self.assertLess(last_norm, ev.index("prepare"))
                self.assertLess(ev.index("prepare"), verified)
                order = [ev.index(n) for n in ("auditor", "verify", "wire", "entry",
                                               "prepare", "verified", "env", "scrub",
                                               "factory", "call_db", "submit", "connect",
                                               "commit", "close")]
                self.assertEqual(order, sorted(order))
                self.assertEqual(len(harness.factories), 1)
                self.assertEqual(harness.factories[0].total_calls, 1)
                self.assertEqual(len(db.connect_calls), 1)
                self.assertEqual(db.connect_calls[0][1], {"attempts": 1, "delay": 0})
                self.assertEqual(len(db.submit_calls), 1)
                # Nothing after verification: no read, JSON decode, normalize or prepare.
                after = [e for e in ev[verified:]
                         if e.startswith("read:") or e in ("json", "prepare", "verify",
                                                           "normalize", "wire", "entry")]
                self.assertEqual(after, [])

    def test_submit_receives_identical_unmodified_objects(self):
        ws = self.ws(twse="ms950").write()
        db = FakeDB(self)
        harness, result = self.run_cli(ws.cli(), db=db)
        res = self.assert_ok(result)
        connect, event, rows = db.submit_calls[0]
        self.assertIs(connect, harness.factories[0])
        self.assertIs(event, harness.vb.prepared.event)
        self.assertIs(rows, harness.vb.prepared.rows)
        self.assertEqual(repr((event, rows)), harness.snapshot)  # not mutated in place
        self.assertIs(harness.vb.result["prepared"], harness.vb.prepared.prepared)
        self.assertEqual(res["prepared"], harness.vb.prepared.prepared)
        self.assertEqual(db.described[0]["payload_sha256"], res["prepared"]["payload_sha256"])

    def test_files_mutated_after_verify_are_not_reread(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        io_attempts = []
        expected = {}
        ws = self.ws(twse="ms950", tpex="ms950").write()

        def forbid(*a, **k):
            io_attempts.append(1)
            raise AssertionError("file opened after verification")

        def after_verify(vb):
            # Test hook: runs once verify_bundle returned, before env/submit.
            expected["payload"] = vb.result["prepared"]["payload_sha256"]
            for name in ("twse.txt", "twse.http.bin", "universe.json", "manifest.json"):
                with open(ws.path(name), "wb") as fh:
                    fh.write(b"replaced after verification")
            for name in ("tpex.txt", "tpex.http.bin", "provenance.json"):
                os.remove(ws.path(name))
            stack.enter_context(mock.patch.object(os, "open", forbid))
            stack.enter_context(mock.patch("builtins.open", forbid))
            stack.enter_context(mock.patch("io.open", forbid))

        db = FakeDB(self)
        harness, result = self.run_cli(ws.cli(), db=db, after_verify=after_verify)
        stack.close()
        res = self.assert_ok(result)
        self.assertEqual(io_attempts, [])
        self.assertEqual(res["manifest_sha256"], ws.manifest_sha)
        self.assertEqual(res["provenance_sha256"], ws.prov_sha)
        self.assertEqual(res["prepared"]["payload_sha256"], expected["payload"])
        self.assertEqual(res["receipt"]["payload_sha256"], expected["payload"])
        # The receipt submission saw the retained verified data, not the changed files.
        self.assertEqual(db.described[0]["payload_sha256"], expected["payload"])
        _, event, rows = db.submit_calls[0]
        self.assertIs(event, harness.vb.prepared.event)
        self.assertIs(rows, harness.vb.prepared.rows)
        self.assertEqual(repr((event, rows)), harness.snapshot)
        after = [e for e in harness.events[harness.events.index("verified"):]
                 if e.startswith("read:") or e in ("json", "prepare", "verify", "normalize")]
        self.assertEqual(after, [])
        # Scope: retained verified bytes for this invocation only; not DB-level
        # enforcement and not a defence against other writers.


# --------------------------------------------------------------------------
# Refusals that must never reach the environment or the database
# --------------------------------------------------------------------------


class RefusalBeforeDatabaseTests(Base):
    def spec(self, header, wire, text, mime="text/csv", charset="utf-8", codec="utf-8"):
        return Spec(header, wire, text, mime, charset, codec)

    def test_invalid_input_never_touches_environment_or_database(self):
        utf8 = TWSE_TEXT.encode()
        cases = []

        def add(label, build, stage, code):
            cases.append((label, build, stage, code))

        def tampered_text():
            ws = self.ws().write()
            with open(ws.path("twse.txt"), "ab") as fh:
                fh.write(b" ")
            return ws.cli()
        add("tampered text", tampered_text, "twse", "hash_mismatch")

        def tampered_wire():
            ws = self.ws().write()
            with open(ws.path("tpex.http.bin"), "ab") as fh:
                fh.write(b" ")
            return ws.cli()
        add("wire hash", tampered_wire, "provenance", "provenance_mismatch")

        def text_binding():
            ws = self.ws(twse=self.spec("text/csv; charset=utf-8", utf8, utf8 + b"\n")).write()
            return ws.cli()
        add("wire/text binding", text_binding, "decode", "wire_text_mismatch")

        def bom_text_only():
            ws = self.ws(twse=self.spec("text/csv; charset=utf-8", utf8, BOM + utf8)).write()
            return ws.cli()
        add("bom on text only", bom_text_only, "decode", "wire_text_mismatch")

        def decode_failure():
            ws = self.ws(twse=self.spec("text/csv; charset=utf-8", b"\xff\xfe\"x\"\n",
                                        b"x\n")).write()
            return ws.cli()
        add("decode failure", decode_failure, "decode", "decode_failed")

        def cp950_declared_utf8():
            text = TWSE_TEXT
            ws = self.ws(twse=self.spec("text/csv; charset=utf-8", text.encode("cp950"),
                                        text.encode("utf-8"))).write()
            return ws.cli()
        add("cp950 declared utf-8", cp950_declared_utf8, "decode", "decode_failed")

        def utf8_too_large():
            wire = b"\xa4\x51" * 3_000_000  # 6 MB wire -> 9 MB UTF-8
            ws = self.ws(twse=self.spec("text/csv; charset=ms950", wire, b"x\n",
                                        charset="ms950", codec="cp950")).write()
            return ws.cli()
        add("utf8 too large", utf8_too_large, "decode", "utf8_too_large")

        def bad_header():
            ws = self.ws(twse=self.spec("text/csv; charset=big5", utf8, utf8)).write()
            return ws.cli()
        add("header rejected by codec", bad_header, "provenance", "schema_invalid")

        def bad_claim():
            ws = self.ws().write(mutate_prov=put("claims", "production_deployed", True))
            return ws.cli()
        add("claim true", bad_claim, "provenance", "schema_invalid")

        def capture_status():
            ws = self.ws().write(mutate_prov=put("markets", "twse", "status", 404))
            return ws.cli()
        add("status 404", capture_status, "provenance", "provenance_mismatch")

        def v1_bundle_shape():
            def v1(p):
                for key in ("mode", "observation_basis", "original_published_at", "markets"):
                    del p[key]
                p.update(schema="quote-bundle-provenance/1", mode=REPLAY,
                         recorded_at=SIMULATED_TPEX_DONE,
                         observation_basis="caller-declared-replay-time",
                         original_observed_at=None)
            return self.ws().write(mutate_prov=v1).cli()
        add("v1 provenance shape", v1_bundle_shape, "provenance", "mode_mismatch")

        def archived_manifest():
            ws = self.ws().write(mutate_manifest=put("markets", "twse", "encoding",
                                                     "legacy-string-base64"))
            return ws.cli()
        add("archived-style manifest", archived_manifest, "manifest", "schema_invalid")

        def manifest_pin():
            return self.ws().write().cli(manifest_sha="0" * 64)
        add("manifest pin", manifest_pin, "manifest", "hash_mismatch")

        def provenance_pin():
            return self.ws().write().cli(prov_sha="0" * 64)
        add("provenance pin", provenance_pin, "provenance", "hash_mismatch")

        def missing_universe():
            ws = self.ws().write()
            os.remove(ws.path("universe.json"))
            return ws.cli()
        add("missing universe", missing_universe, "universe", "file_unreadable")

        def missing_wire():
            ws = self.ws().write()
            os.remove(ws.path("twse.http.bin"))
            return ws.cli()
        add("missing wire", missing_wire, "twse", "file_unreadable")

        for label, build, stage, code in cases:
            with self.subTest(label):
                argv = build()
                db = FakeDB(self)
                harness, result = self.run_cli(argv, db=db)
                self.assert_failure(result, 2, stage, code, unknown=False, checked=False)
                self.assert_no_db_events(harness, db)
                self.assertNotIn("prepare", harness.events)  # every case fails before prepare
                self.assert_env_untouched()

    def test_archived_replay_mode_is_a_usage_error_before_loading(self):
        ws = self.ws().write()
        with mock.patch.object(vi, "_load_pinned_auditor",
                               side_effect=AssertionError("loaded")):
            self.assert_failure(run_main(ws.cli(mode=REPLAY)), 2, "arguments", "usage_error",
                                unknown=False, checked=False)
        self.assert_env_untouched()

    def test_codec_decode_error_does_not_leak_header_body_or_path(self):
        spec = Spec("text/csv; charset=ms950", b"SECRETBODY\xa4", b"x", "text/csv", "ms950",
                    "cp950")
        ws = self.ws(twse=spec).write()
        db = FakeDB(self)
        harness, result = self.run_cli(ws.cli(), db=db)
        doc = self.assert_failure(result, 2, "decode", "decode_failed",
                                  unknown=False, checked=False)
        text = json.dumps(doc)
        for secret in ("SECRETBODY", "ms950", "text/csv", self.tmp):
            self.assertNotIn(secret, text)
        self.assert_no_db_events(harness, db)

    def test_codec_liar_is_unexpected_and_never_reaches_environment(self):
        # Injection: a codec whose digest disagrees with the bytes it was given.
        def liar(codec):
            orig = codec.normalize_body

            def normalize(wire, header):
                return orig(wire, header)._replace(wire_sha256="0" * 64)
            codec.normalize_body = normalize

        ws = self.ws().write()
        db = FakeDB(self)
        harness, result = self.run_cli(ws.cli(), db=db, codec_hook=liar)
        self.assert_failure(result, 4, "decode", "unexpected_result",
                            unknown=False, checked=False)
        self.assert_no_db_events(harness, db)
        self.assert_env_untouched()

    def test_pin_tamper_never_touches_environment(self):
        ws = self.ws().write()
        for parts in PINNED_FILES:
            with self.subTest(parts[-1]):
                root = self.copy_runtime("t_" + parts[-1])
                with open(os.path.join(root, *parts), "ab") as fh:
                    fh.write(b"\n# tamper\n")
                db = FakeDB(self)
                with mock.patch.object(vi, "SCRIPT_DIR", root):
                    harness, result = self.run_cli(ws.cli(), db=db)
                self.assert_failure(result, 2, "dependencies", "dependency_hash_mismatch",
                                    unknown=False, checked=False)
                self.assert_no_db_events(harness, db)
                self.assertNotIn("read:manifest.json", harness.events)  # before any data read
                self.assert_env_untouched()

    def test_pinned_codec_and_bundle_read_rules_surface_as_dependency_errors(self):
        ws = self.ws().write()
        for name in ("wire_encoding.py", "quote_bundle.py"):
            root = self.copy_runtime("rules_" + name)
            path = os.path.join(root, name)
            os.rename(path, path + ".real")
            with mock.patch.object(vi, "SCRIPT_DIR", root):
                self.assert_failure(run_main(ws.cli()), 2, "dependencies", "file_unreadable",
                                    unknown=False, checked=False)
                os.symlink(path + ".real", path)
                self.assert_failure(run_main(ws.cli()), 2, "dependencies", "file_unreadable",
                                    unknown=False, checked=False)
                os.remove(path)
                with open(path, "wb") as fh:
                    fh.write(b"#" * (256 * 1024 + 1))
                self.assert_failure(run_main(ws.cli()), 2, "dependencies", "file_too_large",
                                    unknown=False, checked=False)
            self.assert_env_untouched()

    def test_untouched_runtime_copy_works(self):
        ws = self.ws().write()
        root = self.copy_runtime("good")
        with mock.patch.object(vi, "SCRIPT_DIR", root):
            harness, result = self.run_cli(ws.cli(), db=FakeDB(self))
        self.assert_ok(result)
        self.assertEqual(os.path.dirname(harness.auditor.__file__), root)

    def test_auditor_bootstrap_read_rules(self):
        ws = self.ws().write()
        root = self.copy_runtime("rules")
        path = os.path.join(root, "provenance_audit_v2.py")
        os.rename(path, path + ".real")

        def check(code):
            with mock.patch.object(vi, "SCRIPT_DIR", root):
                result = run_main(ws.cli())
            self.assert_failure(result, 2, "dependencies", code, unknown=False, checked=False)
            self.assert_env_untouched()

        check("file_unreadable")  # missing
        os.symlink(path + ".real", path)
        check("file_unreadable")  # symlink refused
        os.remove(path)
        with open(path, "wb") as fh:
            fh.write(b"#" * (256 * 1024 + 1))
        check("file_too_large")
        os.remove(path)
        with open(path, "wb") as fh:
            fh.write(b"#" * (256 * 1024))
        check("dependency_hash_mismatch")  # inside the bound, wrong bytes
        os.remove(path)
        os.mkdir(path)
        check("file_not_regular")

    def test_planted_importable_modules_are_ignored(self):
        ws = self.ws().write()
        planted = types.ModuleType("provenance_audit_v2")
        calls = []

        def bad(*a, **k):
            calls.append(1)
            raise AssertionError("planted module used")
        planted.verify_bundle = bad
        planted.audit_bundle = bad
        plant_dir = os.path.join(self.tmp, "plant")
        os.mkdir(plant_dir)
        with open(os.path.join(plant_dir, "provenance_audit_v2.py"), "w") as fh:
            fh.write("raise RuntimeError('planted module imported')\n")
        fakes = {"provenance_audit_v2": planted,
                 "wire_encoding": types.ModuleType("wire_encoding"),
                 "quote_bundle": types.ModuleType("quote_bundle"),
                 "offline_ingest": types.ModuleType("offline_ingest")}
        with mock.patch.dict(sys.modules, fakes), \
                mock.patch.object(sys, "path", [plant_dir] + list(sys.path)):
            harness, result = self.run_cli(ws.cli(), db=FakeDB(self))
        self.assert_ok(result)
        self.assertEqual(calls, [])
        self.assertIsNot(harness.auditor, planted)
        self.assertIsNot(harness.vb.entry, fakes["offline_ingest"])
        self.assertEqual(sha(read_bytes(harness.auditor.__file__)), vi.AUDITOR_SHA256)


# --------------------------------------------------------------------------
# _check_verified (shape check of the in-process verification result)
# --------------------------------------------------------------------------


class CheckVerifiedTests(Base):
    def verified(self):
        ws = self.ws().write()
        auditor = vi._load_pinned_auditor()
        ctx = vi.ApplyContext()
        ctx.command = "apply"
        vb = auditor.verify_bundle(*ws.args(), ctx)
        return ws, auditor, ctx, vb

    def call_check(self, ws, auditor, ctx, vb):
        _, msha, psha, mode = ws.args()
        vi._check_verified(vb, auditor, ctx, msha, psha, mode)

    def test_real_verified_bundle_is_accepted(self):
        ws, auditor, ctx, vb = self.verified()
        self.call_check(ws, auditor, ctx, vb)  # must not raise
        self.assertEqual(vb.result["schema"], "quote-provenance-audit/2")
        self.assertIsNotNone(ctx.codec)

    def test_malformed_results_are_rejected_without_reading(self):
        ws, auditor, ctx, vb = self.verified()
        changes = {
            "schema": lambda r: r.update(schema="quote-provenance-audit/1"),
            "command": lambda r: r.update(command="apply"),
            "status": lambda r: r.update(status="applied"),
            "mode": lambda r: r.update(mode=REPLAY),
            "manifest hash": lambda r: r.update(manifest_sha256="0" * 64),
            "provenance hash": lambda r: r.update(provenance_sha256="0" * 64),
            "consistency false": lambda r: r.update(provenance_consistency_verified=False),
            "consistency missing": lambda r: r.pop("provenance_consistency_verified"),
            "wire flag false": lambda r: r.update(wire_text_binding_verified=False),
            "wire flag missing": lambda r: r.pop("wire_text_binding_verified"),
            "wire flag truthy": lambda r: r.update(wire_text_binding_verified=1),
            "request bytes true": lambda r: r.update(request_bytes_verified=True),
            "request bytes missing": lambda r: r.pop("request_bytes_verified"),
            "basis missing": lambda r: r.pop("observation_basis"),
            "basis wrong": lambda r: r.update(observation_basis="caller-declared-replay-time"),
            "claims missing": lambda r: r.pop("claims"),
            "claims extra key": lambda r: r["claims"].update(extra=False),
            "claims key missing": lambda r: r["claims"].pop("production_deployed"),
            "claims true": lambda r: r["claims"].update(production_deployed=True),
            "claims zero": lambda r: r["claims"].update(source_authenticity_verified=0),
            "db enforced true": lambda r: r.update(database_write_enforced=True),
            "db enforced missing": lambda r: r.pop("database_write_enforced"),
            "prepared identity": lambda r: r.update(prepared=dict(r["prepared"])),
            "report identity": lambda r: r.update(parser_report=dict(r["parser_report"])),
        }
        for label, change in changes.items():
            with self.subTest(label):
                result = copy.copy(vb.result)
                result["claims"] = dict(result["claims"])  # keep other identities intact
                change(result)
                with self.assertRaises(vi.IngestFailure) as cm:
                    self.call_check(ws, auditor, ctx, vb._replace(result=result))
                exc = cm.exception
                self.assertEqual((exc.stage, exc.code, exc.exit_code, exc.unknown),
                                 ("internal", "unexpected_result", 4, False))

    def test_wrong_types_and_foreign_objects_are_rejected(self):
        ws, auditor, ctx, vb = self.verified()
        other_ctx = vi.ApplyContext()
        other_ctx.entry = object()
        for label, subject, use_ctx in (
                ("not a VerifiedBundle", tuple(vb), ctx),
                ("None", None, ctx),
                ("foreign entry", vb, other_ctx),
                ("result not dict", vb._replace(result=list(vb.result)), ctx),
                ("prepared wrong type", vb._replace(prepared=tuple(vb.prepared)), ctx),
                ("dependencies wrong type", vb._replace(dependencies=tuple(vb.dependencies)),
                 ctx)):
            with self.subTest(label), self.assertRaises(vi.IngestFailure) as cm:
                _, msha, psha, mode = ws.args()
                vi._check_verified(subject, auditor, use_ctx, msha, psha, mode)
            self.assertEqual((cm.exception.stage, cm.exception.code),
                             ("internal", "unexpected_result"))

    def test_missing_or_false_wire_flag_rejects_before_environment(self):
        def drop_flag(vb):
            del vb.result["wire_text_binding_verified"]

        def false_flag(vb):
            vb.result["wire_text_binding_verified"] = False

        def enforced(vb):
            vb.result["database_write_enforced"] = True

        def basis_missing(vb):
            del vb.result["observation_basis"]

        def basis_wrong(vb):
            vb.result["observation_basis"] = "caller-declared-replay-time"

        def claims_missing(vb):
            del vb.result["claims"]

        def claims_extra(vb):
            vb.result["claims"]["extra"] = False

        def claims_key_missing(vb):
            del vb.result["claims"]["production_deployed"]

        def claims_true(vb):
            vb.result["claims"]["production_deployed"] = True

        def claims_zero(vb):
            vb.result["claims"]["source_authenticity_verified"] = 0

        for label, hook in (("missing", drop_flag), ("false", false_flag),
                            ("enforced", enforced), ("basis missing", basis_missing),
                            ("basis wrong", basis_wrong), ("claims missing", claims_missing),
                            ("claims extra", claims_extra),
                            ("claims key missing", claims_key_missing),
                            ("claims true", claims_true), ("claims zero", claims_zero)):
            with self.subTest(label):
                ws = self.ws().write()
                db = FakeDB(self)
                harness, result = self.run_cli(ws.cli(), db=db, after_verify=hook)
                self.assert_failure(result, 4, "internal", "unexpected_result",
                                    unknown=False, checked=False)
                self.assert_no_db_events(harness, db)
                self.assert_env_untouched()


# --------------------------------------------------------------------------
# Error normalization of pinned-module failures
# --------------------------------------------------------------------------


class NormalizeTests(Base):
    def loaded_ctx(self):
        auditor = vi._load_pinned_auditor()
        ctx = vi.ApplyContext()
        ctx.auditor = auditor
        ctx.bundle = auditor._load_bundle()
        ctx.codec = auditor._load_wire_codec()
        ctx.entry = ctx.bundle.load_entry()
        ctx.stage = "decode"
        return ctx

    def test_codec_errors_map_to_fixed_labels_without_echo(self):
        ctx = self.loaded_ctx()
        E = ctx.codec.WireEncodingError
        cases = (
            (E("body", "decode_failed"), ("decode", "decode_failed", 2)),
            (E("body", "utf8_too_large"), ("decode", "utf8_too_large", 2)),
            (E("header", "charset_rejected"), ("provenance", "schema_invalid", 2)),
            (E("body", "wire_too_large"), ("decode", "unexpected_result", 4)),
            (E("body", "SECRET_CODE"), ("decode", "unexpected_result", 4)),
        )
        for exc, expected in cases:
            with self.subTest(expected):
                failure = vi._normalize(exc, ctx)
                self.assertEqual((failure.stage, failure.code, failure.exit_code), expected)
                self.assertIs(failure.unknown, False)
                self.assertNotIn("SECRET", repr(failure))
        ctx.db_started = True
        self.assertIs(vi._normalize(E("body", "decode_failed"), ctx).unknown, True)

    def test_foreign_same_named_classes_are_not_trusted(self):
        ctx = self.loaded_ctx()
        for name in ("WireEncodingError", "AuditFailure", "BundleFailure", "CliFailure"):
            with self.subTest(name):
                fake = type(name, (Exception,), {})("SECRET")
                failure = vi._normalize(fake, ctx)
                self.assertEqual((failure.stage, failure.code, failure.exit_code),
                                 ("decode", "unexpected", 4))

    def test_auditor_bundle_and_entry_failures_keep_fixed_labels(self):
        ctx = self.loaded_ctx()
        failure = vi._normalize(ctx.auditor.AuditFailure("decode", "wire_text_mismatch", 2), ctx)
        self.assertEqual((failure.stage, failure.code, failure.exit_code),
                         ("decode", "wire_text_mismatch", 2))
        failure = vi._normalize(ctx.auditor.AuditFailure("somewhere", "SECRET_CODE", 7), ctx)
        self.assertEqual((failure.stage, failure.code, failure.exit_code),
                         ("internal", "unexpected", 4))
        failure = vi._normalize(
            ctx.bundle.BundleFailure("dependencies", "dependency_hash_mismatch"), ctx)
        self.assertEqual((failure.stage, failure.code), ("dependencies",
                                                         "dependency_hash_mismatch"))
        failure = vi._normalize(ctx.entry.CliFailure("connect", "connection_failed", 3), ctx)
        self.assertEqual((failure.stage, failure.code, failure.exit_code, failure.unknown),
                         ("connect", "connection_failed", 3, False))

    def test_new_auditor_codes_are_allowlisted(self):
        for code in ("decode_failed", "utf8_too_large", "wire_text_mismatch"):
            self.assertIn(code, vi.CODES)
            failure = vi.IngestFailure("decode", code, 2)
            self.assertEqual((failure.stage, failure.code), ("decode", code))
        failure = vi.IngestFailure("nowhere", "SECRET_CODE", 99)
        self.assertEqual((failure.stage, failure.code, failure.exit_code),
                         ("internal", "unexpected", 4))


# --------------------------------------------------------------------------
# Arguments and help
# --------------------------------------------------------------------------


class ArgumentTests(Base):
    def no_load(self):
        return mock.patch.object(vi, "_load_pinned_auditor",
                                 side_effect=AssertionError("loaded"))

    def test_api_validation_precedes_any_loading(self):
        ws = self.ws().write()
        good = ws.args()

        class S(str):
            pass

        def call(*args):
            with self.no_load():
                try:
                    vi.apply_bundle(*args)
                except vi.IngestFailure as exc:
                    self.assertIsNone(exc.__cause__)
                    self.assertEqual(str(exc), exc.code)
                    self.assertIs(exc.unknown, False)
                    self.assertIs(exc.provenance_checked_before_submit, False)
                    return (exc.stage, exc.code, exc.exit_code)
            self.fail("no failure")

        def with_(i, value):
            args = list(good)
            args[i] = value
            return args

        for value in (None, b"/x/manifest.json", 5, pathlib.Path(ws.manifest_path),
                      S(ws.manifest_path), "", "/x/other.json", ws.manifest_path + "/",
                      "/x/manifest.json\x00"):
            with self.subTest(path=repr(value)):
                self.assertEqual(call(*with_(0, value)), ("arguments", "usage_error", 2))
        for index in (1, 2):
            for value in (None, True, 0, b"a" * 64, S(ws.manifest_sha), "A" * 64,
                          "a" * 63, "a" * 65, "g" * 64, ws.manifest_sha.upper(), ""):
                with self.subTest(index=index, value=repr(value)):
                    self.assertEqual(call(*with_(index, value)),
                                     ("arguments", "hash_format_invalid", 2))
        for value in (None, 1, b"http-capture", S(CAPTURE), "auto", "HTTP-CAPTURE", "",
                      REPLAY, "archived_replay", "http_capture", "capture"):
            with self.subTest(mode=repr(value)):
                self.assertEqual(call(*with_(3, value)), ("arguments", "usage_error", 2))
        self.assert_env_untouched()

    def test_api_rejects_foreign_or_reused_context(self):
        ws = self.ws().write()
        reused = vi.ApplyContext()
        reused.db_started = True
        verified = vi.ApplyContext()
        verified.verification_complete = True
        codec_used = vi.ApplyContext()
        codec_used.codec = object()  # new v2 field must be fresh (None)
        staged = vi.ApplyContext()
        staged.stage = "submit"
        auditor_set = vi.ApplyContext()
        auditor_set.auditor = object()
        for ctx in (object(), types.SimpleNamespace(command=None, stage="arguments"),
                    reused, verified, codec_used, staged, auditor_set):
            with self.subTest(type(ctx).__name__), self.no_load():
                with self.assertRaises(vi.IngestFailure) as cm:
                    vi.apply_bundle(*ws.args(), ctx=ctx)
                self.assertEqual((cm.exception.stage, cm.exception.code),
                                 ("arguments", "usage_error"))
        self.assert_env_untouched()

    def test_cli_usage_errors_without_echo_or_loading(self):
        ws = self.ws().write()
        good = ws.cli()
        bad = [
            [],
            ["frobnicate"],
            ["apply"],
            ["APPLY"] + good[1:],
            ["audit"] + good[1:],
            ["inspect"] + good[1:],
            good + ["--unknown", SECRET_ARG],
            good + ["--manifest", SECRET_ARG],
            good + [SECRET_ARG],
            good[:-2],
            good[:-2] + ["--manifest", SECRET_ARG],
            ["--manif" if a == "--manifest" else a for a in good],
            ["--require" if a == "--require-mode" else a for a in good],
            ["--help", SECRET_ARG],
            ["-h"],
            ["apply", "--help"],
            ["--help", "apply"],
            good[:2] + [b"/x/manifest.json"] + good[3:],
            good[:1] + [b"--manifest"] + good[2:],
        ]
        for i in range(1, 9, 2):
            argv = list(good)
            argv[i:i + 2] = [argv[i] + "=" + argv[i + 1]]
            bad.append(argv)
        for argv in bad:
            with self.subTest(argv=[repr(a) for a in argv[:3]]), self.no_load():
                result = run_main(argv)
                command = "apply" if argv and argv[0] == "apply" else None
                self.assert_failure(result, 2, "arguments", "usage_error",
                                    unknown=False, checked=False, command=command)
        self.assert_env_untouched()

    def test_cli_bad_hash_mode_and_basename_load_nothing(self):
        ws = self.ws().write()
        argv = ws.cli()
        upper = list(argv)
        upper[upper.index("--expected-manifest-sha256") + 1] = ws.manifest_sha.upper()
        bad_mode = list(argv)
        bad_mode[-1] = "auto"
        replay_mode = list(argv)
        replay_mode[-1] = REPLAY
        other = list(argv)
        other[2] = ws.path("universe.json")
        for case, code in ((upper, "hash_format_invalid"), (bad_mode, "usage_error"),
                           (replay_mode, "usage_error"), (other, "usage_error")):
            with self.subTest(code=code), self.no_load():
                self.assert_failure(run_main(case), 2, "arguments", code,
                                    unknown=False, checked=False)
        self.assert_env_untouched()

    def test_help_loads_nothing_and_does_no_io(self):
        def no_io(*a, **k):
            raise AssertionError("io")

        with self.no_load(), mock.patch.object(os, "open", no_io), \
                mock.patch.object(os, "stat", no_io), \
                mock.patch.object(os, "listdir", no_io):
            code, out, err = run_main(["--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("apply", out)
        self.assertIn("--require-mode http-capture", out)
        self.assertNotIn("archived-replay", out)
        self.assertNotIn(SECRET, out)
        self.assert_env_untouched()

    def test_arguments_are_not_taken_from_environment(self):
        with mock.patch.dict(os.environ, {"MANIFEST": "x", "REQUIRE_MODE": CAPTURE}), \
                self.no_load():
            self.assert_failure(run_main([]), 2, "arguments", "usage_error",
                                unknown=False, checked=False, command=None)


# --------------------------------------------------------------------------
# Environment handling
# --------------------------------------------------------------------------


class EnvironmentTests(Base):
    def test_only_five_postgres_values_are_passed_and_pg_scrubbed(self):
        ws = self.ws().write()
        db = FakeDB(self)
        _, result = self.run_cli(ws.cli(), db=db)
        self.assert_ok(result)
        self.assertEqual(len(db.connect_calls), 1)
        self.assertEqual(db.connect_calls[0][0], GOOD_ENV)
        self.assertEqual([k for k in os.environ if k.startswith("PG")], [])
        # Non-PG variables are neither consumed nor removed.
        self.assertEqual(os.environ["DATABASE_URL"], POISON_ENV["DATABASE_URL"])
        for key, value in GOOD_ENV.items():
            self.assertEqual(os.environ[key], value)

    def test_missing_or_empty_postgres_value_refuses_without_connect(self):
        ws = self.ws().write()
        root = self.copy_runtime("dotenv")
        dotenv = "".join("%s=%s\n" % kv for kv in GOOD_ENV.items()).encode()
        for directory in (ws.dir, root):
            with open(os.path.join(directory, ".env"), "wb") as fh:
                fh.write(dotenv)
        real_open = os.open
        opened = []

        def recording_open(path, *a, **k):
            opened.append(os.path.basename(os.fspath(path)))
            return real_open(path, *a, **k)

        for key in GOOD_ENV:
            for value in (None, ""):
                with self.subTest(key=key, value=repr(value)), \
                        mock.patch.dict(os.environ), \
                        mock.patch.object(vi, "SCRIPT_DIR", root), \
                        mock.patch.object(os, "open", recording_open):
                    if value is None:
                        del os.environ[key]
                    else:
                        os.environ[key] = value
                    db = FakeDB(self)
                    harness, result = self.run_cli(ws.cli(), db=db)
                    self.assert_failure(result, 2, "environment", "env_missing",
                                        unknown=False, checked=True)
                    self.assertEqual(harness.events.count("env"), 1)
                    for name in ("scrub", "factory", "call_db", "connect", "submit"):
                        self.assertNotIn(name, harness.events)
                    self.assertEqual(db.connect_calls, [])
                    self.assert_env_untouched()  # scrub not reached
        self.assertNotIn(".env", opened)

    def test_invalid_port_is_config_error_with_real_connect_from_env(self):
        ws = self.ws().write()
        for port in ("not-a-port", "0", "65536", "05432", "54 32"):
            with self.subTest(port=port), mock.patch.dict(os.environ, {"POSTGRES_PORT": port}):
                db = FakeDB(self, real_connect=True)
                harness, result = self.run_cli(ws.cli(), db=db)
                self.assert_failure(result, 2, "connect", "connection_config_invalid",
                                    unknown=False, checked=True)
                self.assertEqual(len(db.connect_calls), 1)
                self.assertEqual(db.connect_calls[0][1], {"attempts": 1, "delay": 0})
                self.assertEqual(len(db.submit_calls), 1)
                self.assertEqual(harness.factories[0].total_calls, 1)
                self.assertEqual(db.conns, [])
                self.assertEqual(db.real_psycopg2_calls, [])


# --------------------------------------------------------------------------
# Database outcome classification (SIMULATED adapters, real _call_db)
# --------------------------------------------------------------------------


class DatabaseOutcomeTests(Base):
    def run_outcome(self, outcome, commit_error=None, env_effect=None, stdout=None):
        ws = self.ws(twse="ms950").write()
        db = FakeDB(self, outcome)
        db.commit_error = commit_error
        harness, result = self.run_cli(ws.cli(), db=db, env_effect=env_effect, stdout=stdout)
        return harness, db, result

    def assert_one_attempt(self, harness, db, connected=True):
        self.assertEqual(len(harness.factories), 1)
        self.assertEqual(harness.factories[0].total_calls, 1)
        self.assertEqual(len(db.connect_calls), 1)
        self.assertEqual(len(db.submit_calls), 1)
        self.assertEqual(len(db.conns), 1 if connected else 0)
        for conn in db.conns:
            self.assertEqual(conn.closed, 1)

    def test_connection_failure_is_single_attempt_known_outcome(self):
        harness, db, result = self.run_outcome("connect_fail")
        self.assert_failure(result, 3, "connect", "connection_failed",
                            unknown=False, checked=True)
        self.assert_one_attempt(harness, db, connected=False)

    def test_event_conflicts_are_known_not_written(self):
        for outcome, code in (("conflict_reused", "event_conflict_event_id_reused"),
                              ("conflict_parent", "event_conflict_stale_or_missing_parent")):
            with self.subTest(outcome):
                harness, db, result = self.run_outcome(outcome)
                self.assert_failure(result, 3, "submit", code, unknown=False, checked=True)
                self.assert_one_attempt(harness, db)
                self.assertEqual((db.conns[0].commits, db.conns[0].rollbacks), (0, 1))

    def test_schema_mismatch_is_conservatively_unknown(self):
        for outcome in ("schema", "ingestion_schema"):
            with self.subTest(outcome):
                harness, db, result = self.run_outcome(outcome)
                self.assert_failure(result, 3, "submit", "schema_mismatch",
                                    unknown=True, checked=True)
                self.assert_one_attempt(harness, db)
                self.assertEqual(db.conns[0].rollbacks, 1)

    def test_database_failure_with_sanitized_sqlstate(self):
        for pgcode, expected in (("23505", "23505"), ("40P01", "40P01"), ("2350x", None),
                                 ("235051", None), ("23 05", None), (23505, None),
                                 (None, None), ("'; --", None)):
            with self.subTest(pgcode=repr(pgcode)):
                harness, db, result = self.run_outcome(("db_error", pgcode))
                self.assert_failure(result, 3, "submit", "database_failure",
                                    unknown=True, checked=True, sqlstate=expected)
                self.assert_one_attempt(harness, db)
                self.assertEqual((db.conns[0].commits, db.conns[0].rollbacks), (0, 1))

    def test_commit_failure_is_unknown_and_not_retried(self):
        harness, db, result = self.run_outcome("apply", commit_error=FakePgError("08006"))
        self.assert_failure(result, 3, "submit", "database_failure",
                            unknown=True, checked=True, sqlstate="08006")
        self.assert_one_attempt(harness, db)
        self.assertEqual((db.conns[0].commits, db.conns[0].rollbacks), (1, 1))

    def test_interrupt_or_unexpected_before_connect_is_known(self):
        for effect, exit_code, code in ((KeyboardInterrupt(), 130, "interrupted"),
                                        (RuntimeError(SECRET), 4, "unexpected")):
            with self.subTest(code):
                harness, db, result = self.run_outcome("apply", env_effect=effect)
                self.assert_failure(result, exit_code, "environment", code,
                                    unknown=False, checked=True)
                self.assertEqual(db.connect_calls, [])
                self.assertEqual(db.submit_calls, [])
                self.assert_env_untouched()

    def test_interrupt_after_connect_started_is_unknown(self):
        for outcome, connected in (("interrupt", True), ("connect_interrupt", False)):
            with self.subTest(outcome):
                harness, db, result = self.run_outcome(outcome)
                self.assert_failure(result, 130, "submit", "interrupted",
                                    unknown=True, checked=True)
                self.assert_one_attempt(harness, db, connected=connected)
                for conn in db.conns:
                    self.assertEqual((conn.commits, conn.rollbacks), (0, 1))

    def test_unexpected_receipt_status_is_unknown(self):
        for receipt in ({"status": "applied_maybe"}, {}, {"status": None},
                        {"status": b"applied"}, ["applied"], None, "applied"):
            with self.subTest(receipt=repr(receipt)):
                harness, db, result = self.run_outcome(("return", receipt))
                self.assert_failure(result, 4, "submit", "unexpected_result",
                                    unknown=True, checked=True)
                self.assert_one_attempt(harness, db)
                self.assertEqual(db.conns[0].commits, 1)

    def test_result_serialization_failure_is_unknown(self):
        harness, db, result = self.run_outcome("nan_receipt")
        self.assert_failure(result, 4, "output", "output_failed", unknown=True, checked=True)
        self.assert_one_attempt(harness, db)
        self.assertEqual(db.conns[0].commits, 1)

    def test_stdout_failure_after_success_is_unknown(self):
        for exc, code in ((OSError("pipe " + SECRET), "output_failed"),
                          (ValueError("closed"), "output_failed"),
                          (RuntimeError(SECRET), "unexpected")):
            with self.subTest(type(exc).__name__):
                harness, db, result = self.run_outcome("apply", stdout=BadStream(exc))
                self.assert_failure(result, 4, "output", code, unknown=True, checked=True)
                self.assert_one_attempt(harness, db)
                self.assertEqual(db.conns[0].commits, 1)

    def test_api_failure_carries_labels_only(self):
        ws = self.ws().write()
        db = FakeDB(self, ("db_error", "23505"))
        harness = Harness(db)
        with harness.patch():
            with self.assertRaises(vi.IngestFailure) as cm:
                vi.apply_bundle(*ws.args())
        exc = cm.exception
        self.assertEqual((exc.stage, exc.code, exc.exit_code, exc.unknown, exc.sqlstate,
                          exc.provenance_checked_before_submit),
                         ("submit", "database_failure", 3, True, "23505", True))
        self.assertIsNone(exc.__cause__)
        self.assertEqual(str(exc), "database_failure")
        self.assertNotIn(SECRET, repr(exc))
        self.assertEqual(exc.args, ("database_failure",))

    def test_api_keyboard_interrupt_propagates_with_conservative_context(self):
        ws = self.ws().write()
        db = FakeDB(self, "interrupt")
        harness = Harness(db)
        ctx = vi.ApplyContext()
        with harness.patch():
            with self.assertRaises(KeyboardInterrupt):
                vi.apply_bundle(*ws.args(), ctx=ctx)
        self.assertIs(ctx.db_started, True)
        self.assertIs(ctx.verification_complete, True)


# --------------------------------------------------------------------------
# Side effects, pins and claims
# --------------------------------------------------------------------------


class NoSideEffectTests(Base):
    def pinned_hashes(self):
        return {parts: sha(read_bytes(os.path.join(vi.SCRIPT_DIR, *parts)))
                for parts in PINNED_FILES + (("verified_ingest_v2.py",),)}

    def test_no_filesystem_writes_network_or_pin_mutation(self):
        write_flags = (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        real_open = os.open

        def guarded_open(path, flags, *a, **k):
            if flags & write_flags:
                raise AssertionError("write-capable open")
            return real_open(path, flags, *a, **k)

        def forbidden(*a, **k):
            raise AssertionError("forbidden side effect")

        pins_before = self.pinned_hashes()
        for kinds in (("utf8", "utf8"), ("ms950", "ms950")):
            with self.subTest(kinds):
                ws = self.ws(twse=kinds[0], tpex=kinds[1]).write()
                before = snapshot(self.tmp)
                db = FakeDB(self)
                with mock.patch.object(os, "open", guarded_open), \
                        mock.patch.object(os, "mkdir", forbidden), \
                        mock.patch.object(os, "unlink", forbidden), \
                        mock.patch.object(os, "remove", forbidden), \
                        mock.patch.object(os, "rename", forbidden), \
                        mock.patch.object(os, "replace", forbidden), \
                        mock.patch.object(os, "link", forbidden), \
                        mock.patch.object(os, "symlink", forbidden), \
                        mock.patch.object(socket.socket, "connect", forbidden), \
                        mock.patch.object(socket, "create_connection", forbidden), \
                        mock.patch.object(socket, "getaddrinfo", forbidden):
                    _, result = self.run_cli(ws.cli(), db=db)
                self.assert_ok(result)
                self.assertEqual(snapshot(self.tmp), before)
        self.assertEqual(self.pinned_hashes(), pins_before)

    def test_pin_constants_are_the_documented_values(self):
        self.assertEqual(
            vi.AUDITOR_SHA256,
            "26208bbe3a3990d20d895d9f00130f4b8283e45bcb8d68a72825f75dcfc4848a")
        self.assertEqual(vi.AUDITOR_NAME, "provenance_audit_v2.py")
        self.assertEqual(
            sha(read_bytes(os.path.join(vi.SCRIPT_DIR, "provenance_audit_v2.py"))),
            vi.AUDITOR_SHA256)
        auditor = vi._load_pinned_auditor()
        self.assertEqual(
            auditor.WIRE_SHA256,
            "0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5")
        self.assertEqual(
            auditor.BUNDLE_SHA256,
            "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d")
        self.assertEqual(sha(read_bytes(os.path.join(vi.SCRIPT_DIR, "wire_encoding.py"))),
                         auditor.WIRE_SHA256)
        self.assertEqual(sha(read_bytes(os.path.join(vi.SCRIPT_DIR, "quote_bundle.py"))),
                         auditor.BUNDLE_SHA256)
        entry_hash = sha(read_bytes(os.path.join(vi.SCRIPT_DIR, "offline_ingest.py")))
        self.assertEqual(
            entry_hash,
            "b6d6763c262c60b9641d8db7b7790cee3216de879a6f6fa4ec148d286f01f6f6")
        entry = auditor._load_bundle().load_entry()
        self.assertEqual(entry.DEPENDENCY_SHA256, {
            "archive": "ac63e269868c8ab50970f0cf29f9384cb4bf17616cd1c3507d6e9d390513ad48",
            "quotes": "c95657ce0e334023296f393055367eac9cd03ab3a2a7f085400ba92fe390a29f",
            "ingestion": "150049c81af18d760817ecff864d59a70fcabfd424d703d2118906a3dea4fedf",
            "receipts": "fe785398d794e288cf6458378b7b99c778ea1927c8f1c52a308e8bdaa0f8e5b8",
        })
        self.assertNotIn(auditor, sys.modules.values())

    def test_result_has_no_global_enforcement_claim_and_claims_are_false(self):
        ws = self.ws().write()
        _, result = self.run_cli(ws.cli(), db=FakeDB(self))
        res = self.assert_ok(result)
        self.assertNotIn("database_write_enforced", json.dumps(res))
        self.assertEqual(res["claims"], {k: False for k in CLAIM_KEYS})
        self.assertIs(res["request_bytes_verified"], False)

    def test_no_secrets_in_any_output_for_success_and_failures(self):
        ws = self.ws().write()
        _, ok = self.run_cli(ws.cli(), db=FakeDB(self))
        self.assert_clean_text(ok[1])
        self.assertEqual(ok[2], "")
        for outcome in ("connect_fail", "schema", ("db_error", "23505"), "conflict_reused"):
            with self.subTest(outcome):
                ws2 = self.ws().write()
                _, failed = self.run_cli(ws2.cli(), db=FakeDB(self, outcome))
                self.assert_clean_text(failed[1] + failed[2])
                self.assertEqual(failed[1], "")


if __name__ == "__main__":
    unittest.main()
