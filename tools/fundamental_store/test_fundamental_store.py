"""Stdlib unittest suite for fundamental_store.py.

No real database, no network, no subprocesses.  Database behaviour is simulated
by a fake connection/cursor that follows the psycopg2 call signatures
(``set_session(isolation_level=None, readonly=None, deferrable=None,
autocommit=None)``, ``cursor()``, ``execute(query, vars=None)``, ``fetchall()``,
``commit()``, ``rollback()``, ``close()``; bytea comes back as ``memoryview``) and
answers only the exact SQL constants of the module - anything else is an error.

Run beside fundamental_store.py, revenue_json.py, valuation_json.py, Dockerfile,
Dockerfile-reference, requirements.lock, wheel-manifest.json and .env.example:

    python -m unittest test_fundamental_store
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

import fundamental_store as fs

HERE = os.path.dirname(os.path.realpath(__file__))

TASK_PINS = {
    "revenue_json.py": "f9c8efdae767a5e4eac080adfa60ed79874cc22149eb3f803c7ec6260499fa89",
    "valuation_json.py": "8fc631a7697e64e67d8274f8fe7ddf5490af1ef7635e109e27714e8a16c0884a",
}

OBS = "2026-12-22T01:02:03.456789Z"
OBS2 = "2026-12-22T01:02:03.456790Z"


def canon(obj):
    return (json.dumps(obj, ensure_ascii=True, allow_nan=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def load_parser_for_test(name):
    spec = importlib.util.spec_from_file_location("_test_" + name[:-3],
                                                  os.path.join(HERE, name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------ fixtures

REV_FIELDS = (
    "出表日期", "資料年月", "公司代號", "公司名稱", "產業別", "營業收入-當月營收",
    "營業收入-上月營收", "營業收入-去年當月營收", "營業收入-上月比較增減(%)",
    "營業收入-去年同月增減(%)", "累計營業收入-當月累計營收", "累計營業收入-去年累計營收",
    "累計營業收入-前期比較增減(%)", "備註",
)


def rev_row(code, amount, report="1151210", period="11511"):
    row = {name: "" for name in REV_FIELDS}
    row.update({
        "出表日期": report, "資料年月": period, "公司代號": code,
        "公司名稱": "公司" + code, "產業別": "其他", "營業收入-當月營收": amount,
        "營業收入-上月比較增減(%)": "-1.50", "備註": "-",
    })
    return row


def revenue_body():
    rows = [
        rev_row("0050", "0"),
        rev_row("1101", "-12345"),
        rev_row("2330", "9007199254740993"),
        rev_row("9999", "9" * 64, report="1160110"),
    ]
    return json.dumps(rows, ensure_ascii=False).encode("utf-8")


def valuation_twse_body():
    rows = [
        {"Date": "20261218", "Code": "2330", "Name": "台積電", "ClosePrice": "1050.00",
         "DividendYield": "1.50", "DividendYear": "2025", "PEratio": "",
         "PBratio": "8.10", "FiscalYearQuarter": "2025Q3"},
        {"Date": "20261218", "Code": "0050", "Name": "ETF", "ClosePrice": "",
         "DividendYield": "0.00", "DividendYear": "N/A", "PEratio": "-3.20",
         "PBratio": "0", "FiscalYearQuarter": "-"},
    ]
    return json.dumps(rows, ensure_ascii=False).encode("utf-8")


def valuation_tpex_body():
    rows = [
        {"Date": "1151218", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶",
         "PriceEarningRatio": "N/A", "DividendPerShare": "0.00", "YieldRatio": "-1.20",
         "PriceBookRatio": "2.50"},
        {"Date": "1151218", "SecuritiesCompanyCode": "5347", "CompanyName": "世界",
         "PriceEarningRatio": "12.340", "DividendPerShare": "4.5000",
         "YieldRatio": "0", "PriceBookRatio": "1.00"},
    ]
    return json.dumps(rows, ensure_ascii=False).encode("utf-8")


CASES = {
    ("revenue", "twse"): (revenue_body, "2026-11"),
    ("revenue", "tpex"): (revenue_body, "2026-11"),
    ("valuation", "twse"): (valuation_twse_body, "2026-12-18"),
    ("valuation", "tpex"): (valuation_tpex_body, "2026-12-18"),
}


class TempDirMixin:
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def source(self, dataset="revenue", market="twse", observed_at=OBS, name="in.json"):
        maker, key = CASES[(dataset, market)]
        raw = maker()
        path = self.write(name, raw)
        return (path, hashlib.sha256(raw).hexdigest(), dataset, market, key, observed_at), raw


# ------------------------------------------------------------- fake psycopg2

class FakeDBError(Exception):
    """Stands in for psycopg2.Error (message must never be surfaced)."""


class FakeDB:
    def __init__(self):
        self.committed = {}
        self.rel_rows = [("r", "p")]
        self.col_rows = [tuple(c) for c in fs.EXPECTED_COLUMNS]
        self.pk_rows = [("snapshot_id",)]
        self.fail = {}
        self.commit_then_fail = False
        self.ignore_autocommit = False
        self.before_insert = None
        self.rewrite_on_insert = None
        self.log = []
        self.connections = []
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        self._maybe_fail("connect")
        conn = FakeConnection(self)
        self.connections.append(conn)
        return conn

    def _maybe_fail(self, key):
        exc = self.fail.get(key)
        if exc is not None:
            raise exc

    def executed(self):
        return [entry[1] for entry in self.log if entry[0] == "execute"]


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.autocommit = True           # deliberately NOT the desired value
        self.isolation_level = "SERIALIZABLE"
        self.closed = 0
        self.pending = {}
        self.session_calls = []
        self.commits = self.rollbacks = self.closes = 0
        self.selects = 0

    def set_session(self, isolation_level=None, readonly=None, deferrable=None,
                    autocommit=None):
        self.db.log.append(("set_session",))
        self.session_calls.append({"isolation_level": isolation_level,
                                   "readonly": readonly, "deferrable": deferrable,
                                   "autocommit": autocommit})
        self.db._maybe_fail("set_session")
        if isolation_level is not None:
            self.isolation_level = isolation_level
        if autocommit is not None and not self.db.ignore_autocommit:
            self.autocommit = autocommit

    def cursor(self, name=None, cursor_factory=None, scrollable=None, withhold=False):
        if self.closed:
            raise FakeDBError("connection already closed")
        self.db._maybe_fail("cursor")
        return FakeCursor(self)

    def commit(self):
        self.db.log.append(("commit",))
        self.commits += 1
        if self.db.commit_then_fail:     # committed server-side, then transport error
            self.db.committed.update(self.pending)
            self.pending = {}
            raise FakeDBError("server closed the connection unexpectedly")
        self.db._maybe_fail("commit")
        self.db.committed.update(self.pending)
        self.pending = {}

    def rollback(self):
        self.db.log.append(("rollback",))
        self.rollbacks += 1
        self.pending = {}
        self.db._maybe_fail("rollback")

    def close(self):
        self.db.log.append(("close",))
        self.closes += 1
        self.closed = 1
        self.db._maybe_fail("close")


def _db_row(row):
    return tuple(memoryview(v) if type(v) is bytes else v for v in row)


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = None

    def execute(self, query, vars=None):
        db = self.conn.db
        db.log.append(("execute", query, vars))
        if self.conn.closed:
            raise FakeDBError("closed")
        self._rows = None
        names = (fs.SCHEMA_NAME, fs.TABLE_NAME)
        if query == fs.SQL_SEARCH_PATH:
            assert vars is None
            db._maybe_fail("search_path")
        elif query == fs.SQL_ISOLATION:
            assert vars is None
            level = "read committed" if self.conn.isolation_level == "READ COMMITTED" \
                else "serializable"
            self._rows = [(level,)]
        elif query in (fs.SQL_CREATE_SCHEMA, fs.SQL_CREATE_TABLE):
            assert vars is None
            db._maybe_fail("ddl")
        elif query == fs.SQL_RELATION:
            assert vars == names
            db._maybe_fail("relation")
            self._rows = list(db.rel_rows)
        elif query == fs.SQL_COLUMNS:
            assert vars == names
            self._rows = list(db.col_rows)
        elif query == fs.SQL_PRIMARY_KEY:
            assert vars == names
            self._rows = list(db.pk_rows)
        elif query == fs.SQL_SELECT:
            assert type(vars) is tuple and len(vars) == 1
            self.conn.selects += 1
            db._maybe_fail("select#%d" % self.conn.selects)
            sid = vars[0]
            row = self.conn.pending.get(sid, db.committed.get(sid))
            self._rows = [] if row is None else [_db_row(row)]
        elif query == fs.SQL_INSERT:
            assert type(vars) is tuple and len(vars) == 14
            for (_n, pgtype), value in zip(fs.COLUMNS, vars):
                expected = {"text": str, "integer": int, "bytea": bytes}[pgtype]
                assert type(value) is expected
            db._maybe_fail("insert")
            if db.before_insert is not None:
                db.before_insert(db)
            sid = vars[0]
            if sid in db.committed or sid in self.conn.pending:
                self._rows = []
            else:
                row = tuple(vars)
                if db.rewrite_on_insert is not None:
                    row = db.rewrite_on_insert(row)
                self.conn.pending[sid] = row
                self._rows = [(sid,)]
        else:
            raise FakeDBError("unknown statement")

    def fetchall(self):
        if self._rows is None:
            raise FakeDBError("no results to fetch")
        rows, self._rows = self._rows, []
        return rows

    def close(self):
        pass


class BrokenStream(io.StringIO):
    def write(self, text):
        raise OSError("broken pipe")


def run_cli(argv, stdout=None):
    out = stdout if stdout is not None else io.StringIO()
    err = io.StringIO()
    with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
        code = fs.main(argv)
    return code, (out.getvalue() if not isinstance(out, BrokenStream) else ""), err.getvalue()


ERROR_KEYS = {"schema", "command", "status", "stage", "code", "db_may_have_changed",
              "snapshot_id"}


def cli_args(command, source):
    path, sha, dataset, market, key, observed = source
    return [command, "--dataset", dataset, "--input", path, "--expected-sha256", sha,
            "--market", market, "--expected-key", key, "--observed-at", observed]


# ===================================================================== tests

class ManifestTests(TempDirMixin, unittest.TestCase):
    def test_exact_manifest_bytes_and_id_all_four_combinations(self):
        parsers = {"revenue": load_parser_for_test("revenue_json.py"),
                   "valuation": load_parser_for_test("valuation_json.py")}
        for (dataset, market) in CASES:
            with self.subTest(dataset=dataset, market=market):
                source, raw = self.source(dataset, market)
                sha, key = source[1], source[4]
                parsed = parsers[dataset].parse_response(raw, sha, market, key)
                parsed_body = canon(parsed)
                manifest = {
                    "schema": "fundamental-observation-manifest/1",
                    "dataset": dataset, "market": market, "expected_key": key,
                    "observed_at": OBS, "observation_basis": "caller-asserted",
                    "parser_sha256": TASK_PINS[dataset + "_json.py"],
                    "parser_profile": parsed["profile"],
                    "raw_sha256": sha, "raw_bytes": len(raw),
                    "parsed_sha256": hashlib.sha256(parsed_body).hexdigest(),
                    "parsed_bytes": len(parsed_body),
                    "source_rows": parsed["summary"]["rows"],
                    "claims": {"source_authenticity_verified": False,
                               "historical_availability_verified": False,
                               "evidence_independently_verified": False,
                               "observed_at_verified": False},
                }
                manifest_body = canon(manifest)
                prep = fs._prepare(*source, fs._Ctx("inspect"))
                self.assertEqual(prep.raw_body, raw)
                self.assertEqual(prep.parsed_body, parsed_body)
                self.assertEqual(prep.manifest_body, manifest_body)
                self.assertTrue(manifest_body.endswith(b"}\n"))
                self.assertEqual(manifest_body.count(b"\n"), 1)
                sid = hashlib.sha256(manifest_body).hexdigest()
                self.assertEqual(prep.snapshot_id, sid)
                result = fs.inspect_source(*source)
                self.assertEqual(result["snapshot_id"], sid)
                self.assertEqual(tuple(sorted(result)), tuple(sorted(fs.SUCCESS_KEYS)))
                self.assertEqual(result["status"], "prepared")
                self.assertIs(result["database_applied"], False)
                self.assertIs(result["db_may_have_changed"], False)
                self.assertEqual(result["snapshots_inserted"], 0)
                self.assertEqual(result["claims"], manifest["claims"])
                self.assertEqual(result["parser_profile"], parsed["profile"])

    def test_parsed_body_preserves_values(self):
        source, _ = self.source("revenue", "twse")
        doc = json.loads(fs._prepare(*source, fs._Ctx()).parsed_body)
        amounts = [o["monthly_revenue_amount"] for o in doc["observations"]]
        self.assertEqual(amounts, ["0", "-12345", "9007199254740993", "9" * 64])
        self.assertEqual(doc["summary"]["zero_monthly_revenue"], 1)
        self.assertEqual(doc["summary"]["negative_monthly_revenue"], 1)
        self.assertIs(doc["claims"]["database_applied"], False)
        self.assertIsNone(doc["observations"][0]["unit"])
        self.assertIs(doc["observations"][0]["readiness"], False)

        source, _ = self.source("valuation", "tpex", name="v.json")
        doc = json.loads(fs._prepare(*source, fs._Ctx()).parsed_body)
        m0 = doc["observations"][0]["measurements"]
        self.assertEqual(m0["PriceEarningRatio"],
                         {"source_field": "PriceEarningRatio", "raw": "N/A",
                          "value": None, "status": "source_missing"})
        self.assertEqual(m0["DividendPerShare"]["value"], "0.00")
        self.assertEqual(m0["YieldRatio"]["value"], "-1.20")
        m1 = doc["observations"][1]["measurements"]
        self.assertEqual(m1["DividendPerShare"]["value"], "4.5000")
        self.assertEqual(m1["PriceEarningRatio"]["value"], "12.340")

        source, _ = self.source("valuation", "twse", name="w.json")
        doc = json.loads(fs._prepare(*source, fs._Ctx()).parsed_body)
        self.assertEqual(doc["observations"][0]["measurements"]["PEratio"]["raw"], "")
        self.assertIsNone(doc["observations"][0]["measurements"]["PEratio"]["value"])
        self.assertEqual(doc["observations"][0]["measurements"]["ClosePrice"]["value"],
                         "1050.00")

    def test_deterministic_and_observed_at_changes_id(self):
        source, _ = self.source()
        a = fs.inspect_source(*source)
        b = fs.inspect_source(*source)
        self.assertEqual(a, b)
        other = source[:5] + (OBS2,)
        c = fs.inspect_source(*other)
        self.assertNotEqual(a["snapshot_id"], c["snapshot_id"])
        self.assertEqual(a["raw_sha256"], c["raw_sha256"])
        self.assertEqual(a["parsed_sha256"], c["parsed_sha256"])

    def test_market_is_part_of_identity(self):
        a = fs.inspect_source(*self.source("revenue", "twse")[0])
        b = fs.inspect_source(*self.source("revenue", "tpex", name="b.json")[0])
        self.assertEqual(a["raw_sha256"], b["raw_sha256"])
        self.assertNotEqual(a["snapshot_id"], b["snapshot_id"])


class ArgumentTests(TempDirMixin, unittest.TestCase):
    def assert_rejected_before_io(self, args, code="invalid_argument"):
        db = FakeDB()
        with mock.patch.object(fs, "_read_regular",
                               side_effect=AssertionError("read")) as reader:
            with self.assertRaises(fs.StoreFailure) as cm:
                fs.apply_source(*args, db.factory)
            self.assertFalse(reader.called)
        self.assertEqual(cm.exception.code, code)
        self.assertIs(cm.exception.db_may_have_changed, False)
        self.assertEqual(db.factory_calls, 0)
        with self.assertRaises(fs.StoreFailure):
            fs.inspect_source(*args)

    def test_bad_arguments(self):
        source, _ = self.source()
        path, sha = source[0], source[1]
        bad = [
            (path, sha, "Revenue", "twse", "2026-11", OBS),
            (path, sha, "revenue", "TWSE", "2026-11", OBS),
            (path, sha.upper(), "revenue", "twse", "2026-11", OBS),
            (path, sha[:-1], "revenue", "twse", "2026-11", OBS),
            (path, sha, "revenue", "twse", "2026-11-01", OBS),
            (path, sha, "revenue", "twse", "2026-13", OBS),
            (path, sha, "revenue", "twse", "0000-01", OBS),
            (path, sha, "valuation", "twse", "2026-11", OBS),
            (path, sha, "valuation", "twse", "2026-02-30", OBS),
            (path, sha, "valuation", "twse", "2026-12-18\n", OBS),
            (path, sha, "valuation", "twse", "２026-12-18", OBS),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22T01:02:03Z"),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22T01:02:03.456789+00:00"),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22T01:02:03.456789z"),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22 01:02:03.456789Z"),
            (path, sha, "revenue", "twse", "2026-11", "2016-12-31T23:59:60.000000Z"),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22T24:00:00.000000Z"),
            (path, sha, "revenue", "twse", "2026-11", "2026-02-29T00:00:00.000000Z"),
            (path, sha, "revenue", "twse", "2026-11", "0000-01-01T00:00:00.000000Z"),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22T01:02:03.45678Z"),
            (path, sha, "revenue", "twse", "2026-11", "2026-12-22T01:02:03.456789Z\n"),
            ("", sha, "revenue", "twse", "2026-11", OBS),
            ("a\x00b", sha, "revenue", "twse", "2026-11", OBS),
            (path.encode(), sha, "revenue", "twse", "2026-11", OBS),
            (None, sha, "revenue", "twse", "2026-11", OBS),
        ]

        class S(str):
            pass

        bad.append((path, sha, S("revenue"), "twse", "2026-11", OBS))
        bad.append((path, sha, "revenue", "twse", "2026-11", S(OBS)))
        for args in bad:
            with self.subTest(args=args[2:]):
                self.assert_rejected_before_io(args)

    def test_valid_edge_times_accepted(self):
        for obs in ("0001-01-01T00:00:00.000000Z", "9999-12-31T23:59:59.999999Z",
                    "2024-02-29T12:00:00.000000Z"):
            self.assertTrue(fs._valid_observed_at(obs))
        self.assertTrue(fs._valid_key("valuation", "2000-02-29"))
        self.assertFalse(fs._valid_key("valuation", "1900-02-29"))

    def test_factory_must_be_callable(self):
        source, _ = self.source()
        with mock.patch.object(fs, "_read_regular", side_effect=AssertionError):
            with self.assertRaises(fs.StoreFailure) as cm:
                fs.apply_source(*source, None)
        self.assertEqual(cm.exception.code, "invalid_argument")


class PinAndSourceTests(TempDirMixin, unittest.TestCase):
    def copy_parsers(self, names=("revenue_json.py", "valuation_json.py")):
        pdir = os.path.join(self.tmp, "pins")
        os.mkdir(pdir)
        for name in names:
            shutil.copy(os.path.join(HERE, name), os.path.join(pdir, name))
        return pdir

    def expect(self, source, code):
        db = FakeDB()
        with self.assertRaises(fs.StoreFailure) as cm:
            fs.apply_source(*source, db.factory)
        self.assertEqual(cm.exception.code, code)
        self.assertIs(cm.exception.db_may_have_changed, False)
        self.assertIsNone(cm.exception.snapshot_id)
        self.assertEqual(db.factory_calls, 0)

    def test_pin_mismatch(self):
        pdir = self.copy_parsers()
        with open(os.path.join(pdir, "revenue_json.py"), "ab") as handle:
            handle.write(b"\n# tampered\n")
        source, _ = self.source()
        with mock.patch.object(fs, "SCRIPT_DIR", pdir):
            self.expect(source, "parser_hash_mismatch")
            # valuation parser is untouched and still loads
            vsource, _ = self.source("valuation", "twse", name="v.json")
            fs.inspect_source(*vsource)

    def test_parser_symlink_and_missing(self):
        pdir = os.path.join(self.tmp, "pins")
        os.mkdir(pdir)
        os.symlink(os.path.join(HERE, "revenue_json.py"),
                   os.path.join(pdir, "revenue_json.py"))
        source, _ = self.source()
        with mock.patch.object(fs, "SCRIPT_DIR", pdir):
            self.expect(source, "parser_not_regular")
            vsource, _ = self.source("valuation", "twse", name="v.json")
            self.expect(vsource, "parser_unreadable")

    def test_only_selected_parser_loaded(self):
        pdir = self.copy_parsers(("revenue_json.py",))
        source, _ = self.source()
        with mock.patch.object(fs, "SCRIPT_DIR", pdir):
            self.assertEqual(fs.inspect_source(*source)["status"], "prepared")

    def test_sys_modules_shadow_is_ignored(self):
        fake = types.ModuleType("revenue_json")
        fake.parse_response = lambda *a: {"evil": True}
        with mock.patch.dict(sys.modules, {"revenue_json": fake}):
            source, _ = self.source()
            self.assertEqual(fs.inspect_source(*source)["status"], "prepared")

    def test_invalid_sources(self):
        source, raw = self.source()
        self.expect((source[0], "0" * 64) + source[2:], "source_hash_mismatch")
        bad = self.write("bad.json", b"[1]")
        self.expect((bad, hashlib.sha256(b"[1]").hexdigest()) + source[2:], "source_rejected")
        bom = b"\xef\xbb\xbf" + raw
        p = self.write("bom.json", bom)
        self.expect((p, hashlib.sha256(bom).hexdigest()) + source[2:], "source_rejected")
        # period mismatch is rejected by the parser
        self.expect(source[:4] + ("2026-10",) + source[5:], "source_rejected")
        empty = self.write("empty.json", b"")
        self.expect((empty, hashlib.sha256(b"").hexdigest()) + source[2:], "input_empty")
        self.expect((self.tmp,) + source[1:], "input_not_regular")
        link = os.path.join(self.tmp, "link.json")
        os.symlink(source[0], link)
        self.expect((link,) + source[1:], "input_not_regular")
        self.expect((os.path.join(self.tmp, "nope"),) + source[1:], "input_unreadable")
        big = os.path.join(self.tmp, "big.json")
        with open(big, "wb") as handle:
            handle.truncate(fs.RAW_MAX_BYTES + 1)
        self.expect((big,) + source[1:], "input_too_large")
        fifo = os.path.join(self.tmp, "fifo")
        os.mkfifo(fifo)
        self.expect((fifo,) + source[1:], "input_not_regular")

    def test_parsed_and_manifest_limits_before_connect(self):
        source, _ = self.source()
        db = FakeDB()
        with mock.patch.object(fs, "PARSED_MAX_BYTES", 10):
            with self.assertRaises(fs.StoreFailure) as cm:
                fs.apply_source(*source, db.factory)
        self.assertEqual(cm.exception.code, "parsed_too_large")
        with mock.patch.object(fs, "MANIFEST_MAX_BYTES", 10):
            with self.assertRaises(fs.StoreFailure) as cm:
                fs.apply_source(*source, db.factory)
        self.assertEqual(cm.exception.code, "manifest_too_large")
        self.assertEqual(db.factory_calls, 0)


class OnceTests(TempDirMixin, unittest.TestCase):
    def test_single_read_parse_factory(self):
        source, raw = self.source()
        opened = []
        real_open = os.open

        def counting_open(path, flags, *rest):
            opened.append((os.fsdecode(path), flags))
            return real_open(path, flags, *rest)

        parse_calls = []
        real_loader = fs._load_parser
        loads = []

        def loader(dataset):
            loads.append(dataset)
            module = real_loader(dataset)
            real_parse = module.parse_response

            def counting(*args):
                parse_calls.append(args)
                return real_parse(*args)

            module.parse_response = counting
            return module

        db = FakeDB()
        with mock.patch.object(fs.os, "open", counting_open), \
                mock.patch.object(fs, "_load_parser", loader):
            result = fs.apply_source(*source, db.factory)
        self.assertEqual(result["status"], "inserted")
        paths = [p for p, _ in opened]
        self.assertEqual(paths.count(source[0]), 1)
        self.assertEqual(paths.count(os.path.join(fs.SCRIPT_DIR, "revenue_json.py")), 1)
        self.assertEqual(paths.count(os.path.join(fs.SCRIPT_DIR, "valuation_json.py")), 0)
        for _p, flags in opened:
            self.assertTrue(flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK)
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        self.assertEqual(loads, ["revenue"])
        self.assertEqual(len(parse_calls), 1)
        self.assertIs(type(parse_calls[0][0]), bytes)
        self.assertEqual(parse_calls[0][0], raw)
        self.assertEqual(parse_calls[0][1:], (source[1], "twse", "2026-11"))
        self.assertEqual(db.factory_calls, 1)

    def test_source_swapped_or_deleted_inside_factory(self):
        source, raw = self.source()
        for action in ("replace", "delete"):
            with self.subTest(action=action):
                path = self.write("in.json", raw)
                db = FakeDB()

                def factory():
                    if action == "replace":
                        with open(path, "wb") as handle:
                            handle.write(b"[]")
                    else:
                        os.unlink(path)
                    return db.factory()

                result = fs.apply_source(*source, factory)
                self.assertEqual(result["status"], "inserted")
                row = db.committed[result["snapshot_id"]]
                self.assertEqual(row[11], raw)
                self.assertEqual(hashlib.sha256(row[12]).hexdigest(), result["parsed_sha256"])
                self.assertEqual(hashlib.sha256(row[13]).hexdigest(), result["snapshot_id"])

    def test_no_file_open_after_factory(self):
        source, _ = self.source()
        db = FakeDB()
        patcher = mock.patch.object(fs.os, "open", side_effect=AssertionError("reopen"))

        def factory():
            patcher.start()
            return db.factory()

        try:
            result = fs.apply_source(*source, factory)
        finally:
            patcher.stop()
        self.assertEqual(result["status"], "inserted")


class ApplyTransactionTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.src, self.raw = self.source()

    def prepared(self):
        return fs._prepare(*self.src, fs._Ctx())

    def apply(self, db):
        return fs.apply_source(*self.src, db.factory)

    def fail(self, db, code):
        with self.assertRaises(fs.StoreFailure) as cm:
            self.apply(db)
        self.assertEqual(cm.exception.code, code)
        self.assertIs(cm.exception.db_may_have_changed, True)
        self.assertEqual(cm.exception.snapshot_id, self.prepared().snapshot_id)
        return cm.exception

    def test_insert_then_replay(self):
        db = FakeDB()
        first = self.apply(db)
        self.assertEqual(first["status"], "inserted")
        self.assertEqual(first["snapshots_inserted"], 1)
        self.assertIs(first["database_applied"], True)
        self.assertIs(first["db_may_have_changed"], True)
        conn = db.connections[0]
        self.assertEqual(conn.session_calls, [{"isolation_level": "READ COMMITTED",
                                               "readonly": None, "deferrable": None,
                                               "autocommit": False}])
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (1, 0, 1))
        executed = db.executed()
        self.assertEqual(executed[:2], [fs.SQL_SEARCH_PATH, fs.SQL_ISOLATION])
        self.assertEqual(executed[2:5], [fs.SQL_RELATION, fs.SQL_COLUMNS, fs.SQL_PRIMARY_KEY])
        self.assertEqual(executed[5:], [fs.SQL_SELECT, fs.SQL_INSERT, fs.SQL_SELECT])
        self.assertEqual(db.log[0], ("set_session",))
        self.assertEqual(db.log[-2:], [("commit",), ("close",)])
        stored = db.committed[first["snapshot_id"]]
        self.assertEqual(stored, self.prepared().row())

        db.log = []
        again = self.apply(db)
        self.assertEqual(again["status"], "already_present")
        self.assertEqual(again["snapshots_inserted"], 0)
        self.assertNotIn(fs.SQL_INSERT, db.executed())
        self.assertEqual(db.connections[1].commits, 1)
        self.assertEqual(len(db.committed), 1)

    def test_new_observed_at_is_new_snapshot(self):
        db = FakeDB()
        a = self.apply(db)
        b = fs.apply_source(*(self.src[:5] + (OBS2,)), db.factory)
        self.assertEqual(b["status"], "inserted")
        self.assertNotEqual(a["snapshot_id"], b["snapshot_id"])
        self.assertEqual(len(db.committed), 2)

    def test_existing_row_differs_each_column(self):
        prep = self.prepared()
        base = prep.row()
        for index, (name, pgtype) in enumerate(fs.COLUMNS[1:], start=1):
            with self.subTest(column=name):
                db = FakeDB()
                row = list(base)
                if pgtype == "integer":
                    row[index] = base[index] + 1
                elif pgtype == "bytea":
                    row[index] = base[index] + b" "
                else:
                    row[index] = base[index] + "x"
                db.committed[prep.snapshot_id] = tuple(row)
                self.fail(db, "identity_conflict")
                conn = db.connections[0]
                self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (0, 1, 1))
                self.assertNotIn(fs.SQL_INSERT, db.executed())
                self.assertEqual(db.committed[prep.snapshot_id], tuple(row))

    def test_existing_row_wrong_driver_types(self):
        prep = self.prepared()
        db = FakeDB()
        row = list(prep.row())
        row[10] = str(row[10])   # integer column returned as text
        db.committed[prep.snapshot_id] = tuple(row)
        self.fail(db, "identity_conflict")

    def test_insert_race_identical(self):
        prep = self.prepared()
        db = FakeDB()
        db.before_insert = lambda d: d.committed.setdefault(prep.snapshot_id, prep.row())
        result = self.apply(db)
        self.assertEqual(result["status"], "already_present")
        self.assertEqual(result["snapshots_inserted"], 0)
        self.assertEqual(db.executed()[-2:], [fs.SQL_INSERT, fs.SQL_SELECT])

    def test_insert_race_different(self):
        prep = self.prepared()
        db = FakeDB()
        other = list(prep.row())
        other[12] = b"{}\n"
        db.before_insert = lambda d: d.committed.setdefault(prep.snapshot_id, tuple(other))
        self.fail(db, "identity_conflict")
        self.assertEqual(db.connections[0].commits, 0)

    def test_insert_nothing_returned_and_row_missing(self):
        db = FakeDB()
        original = FakeCursor.execute

        def execute(cur, query, vars=None):
            original(cur, query, vars)
            if query == fs.SQL_INSERT:
                cur.conn.pending.clear()
                cur._rows = []

        with mock.patch.object(FakeCursor, "execute", execute):
            self.fail(db, "conflict_row_missing")

    def test_readback_rewritten_rejected(self):
        db = FakeDB()

        def rewrite(row):
            row = list(row)
            row[12] = row[12].replace(b'"0"', b'"1"', 1)
            return tuple(row)

        db.rewrite_on_insert = rewrite
        self.fail(db, "readback_mismatch")
        conn = db.connections[0]
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (0, 1, 1))
        self.assertEqual(db.committed, {})

    def test_unexpected_insert_returning(self):
        db = FakeDB()
        original = FakeCursor.execute

        def execute(cur, query, vars=None):
            original(cur, query, vars)
            if query == fs.SQL_INSERT:
                cur._rows = [("0" * 64,)]

        with mock.patch.object(FakeCursor, "execute", execute):
            self.fail(db, "database_result_invalid")

    def test_autocommit_not_applied(self):
        db = FakeDB()
        db.ignore_autocommit = True
        self.fail(db, "session_failed")
        self.assertEqual(db.executed(), [])

    def test_isolation_not_read_committed(self):
        db = FakeDB()
        original = FakeConnection.set_session

        def set_session(conn, isolation_level=None, readonly=None, deferrable=None,
                        autocommit=None):
            original(conn, None, readonly, deferrable, autocommit)

        with mock.patch.object(FakeConnection, "set_session", set_session):
            self.fail(db, "session_failed")

    def test_db_stage_errors(self):
        cases = {
            "set_session": "session_failed",
            "cursor": "database_failed",
            "search_path": "database_failed",
            "relation": "database_failed",
            "select#1": "database_failed",
            "insert": "database_failed",
            "select#2": "database_failed",
            "commit": "commit_failed",
        }
        for key, code in cases.items():
            with self.subTest(stage=key):
                db = FakeDB()
                db.fail[key] = FakeDBError("password=secret relation \"x\"")
                exc = self.fail(db, code)
                self.assertNotIn("secret", str(exc))
                conn = db.connections[0]
                self.assertEqual(conn.rollbacks, 1)
                self.assertEqual(conn.closes, 1)
                self.assertEqual(db.factory_calls, 1)
                self.assertEqual(db.committed, {})

    def test_connect_failure_no_retry(self):
        db = FakeDB()
        db.fail["connect"] = FakeDBError("could not connect")
        self.fail(db, "connect_failed")
        self.assertEqual(db.factory_calls, 1)
        with self.assertRaises(fs.StoreFailure) as cm:
            fs.apply_source(*self.src, lambda: None)
        self.assertEqual(cm.exception.code, "connect_failed")
        self.assertIs(cm.exception.db_may_have_changed, True)

    def test_commit_outcome_unknown(self):
        db = FakeDB()
        db.commit_then_fail = True
        self.fail(db, "commit_failed")
        self.assertEqual(len(db.committed), 1)   # it did land; caller cannot know
        db.commit_then_fail = False
        self.assertEqual(self.apply(db)["status"], "already_present")

    def test_close_failure_after_commit(self):
        db = FakeDB()
        db.fail["close"] = FakeDBError("x")
        self.fail(db, "close_failed")
        self.assertEqual(len(db.committed), 1)
        conn = db.connections[0]
        # best-effort cleanup: one rollback + a second close; no reconnect/retry.
        # (rollback cannot undo the already committed row.)
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (1, 1, 2))
        self.assertEqual(db.factory_calls, 1)

    def test_close_failure_cleanup_secondary_errors_keep_primary(self):
        db = FakeDB()
        db.fail["close"] = FakeDBError("x")
        db.fail["rollback"] = FakeDBError("rb")
        self.fail(db, "close_failed")
        conn = db.connections[0]
        self.assertEqual((conn.rollbacks, conn.closes), (1, 2))
        self.assertEqual(len(db.committed), 1)

    def test_close_keyboard_interrupt_cleanup_fails_again(self):
        db = FakeDB()
        # close raises KI both times; rollback also fails in cleanup.
        db.fail["close"] = KeyboardInterrupt()
        db.fail["rollback"] = FakeDBError("rb")
        with self.assertRaises(KeyboardInterrupt) as cm:
            self.apply(db)
        self.assertIs(cm.exception.fundamental_store_db_may_have_changed, True)
        self.assertEqual(cm.exception.fundamental_store_snapshot_id,
                         self.prepared().snapshot_id)
        conn = db.connections[0]
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (1, 1, 2))
        self.assertEqual(db.factory_calls, 1)
        # the committed data is retained (rollback did not and cannot undo it)
        self.assertEqual(list(db.committed), [self.prepared().snapshot_id])
        self.assertEqual(db.committed[self.prepared().snapshot_id], self.prepared().row())

    def test_close_keyboard_interrupt_cli_exit_130(self):
        db = FakeDB()
        db.fail["close"] = KeyboardInterrupt()
        with mock.patch.object(fs, "_cli_connection_factory", return_value=db.factory):
            code, out, err = run_cli(cli_args("apply", self.src))
        self.assertEqual(code, 130)
        self.assertEqual(out, "")
        obj = json.loads(err)
        self.assertEqual(obj["code"], "interrupted")
        self.assertIs(obj["db_may_have_changed"], True)
        self.assertEqual(obj["snapshot_id"], self.prepared().snapshot_id)
        self.assertEqual(len(db.committed), 1)

    def test_secondary_errors_do_not_mask_primary(self):
        for secondary in (FakeDBError("rb"), KeyboardInterrupt()):
            with self.subTest(secondary=type(secondary).__name__):
                db = FakeDB()
                db.fail["select#1"] = FakeDBError("primary")
                db.fail["rollback"] = secondary
                db.fail["close"] = FakeDBError("close")
                self.fail(db, "database_failed")
                conn = db.connections[0]
                self.assertEqual((conn.rollbacks, conn.closes), (1, 1))

    def test_keyboard_interrupt_flags(self):
        db = FakeDB()
        db.fail["select#1"] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt) as cm:
            self.apply(db)
        self.assertIs(cm.exception.fundamental_store_db_may_have_changed, True)
        self.assertEqual(cm.exception.fundamental_store_snapshot_id,
                         self.prepared().snapshot_id)
        conn = db.connections[0]
        self.assertEqual((conn.rollbacks, conn.closes), (1, 1))

        db = FakeDB()
        db.fail["connect"] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt) as cm:
            self.apply(db)
        self.assertIs(cm.exception.fundamental_store_db_may_have_changed, True)

        with mock.patch.object(fs, "_load_parser", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt) as cm:
                self.apply(FakeDB())
        self.assertIs(cm.exception.fundamental_store_db_may_have_changed, False)
        self.assertIsNone(cm.exception.fundamental_store_snapshot_id)

    def test_unexpected_exception_propagates_with_flags(self):
        db = FakeDB()
        with mock.patch.object(fs, "_row_matches", side_effect=RuntimeError("bug")):
            db.committed[self.prepared().snapshot_id] = self.prepared().row()
            with self.assertRaises(RuntimeError) as cm:
                self.apply(db)
        self.assertIs(cm.exception.fundamental_store_db_may_have_changed, True)
        self.assertEqual(db.connections[0].rollbacks, 1)


class SchemaGuardTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.src, _ = self.source()

    def expect(self, db, code):
        with self.assertRaises(fs.StoreFailure) as cm:
            fs.apply_source(*self.src, db.factory)
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(cm.exception.exit_code, 2)
        self.assertNotIn(fs.SQL_INSERT, db.executed())
        self.assertEqual(db.connections[0].commits, 0)
        with self.assertRaises(fs.StoreFailure) as cm:
            fs.init_schema(db.factory)
        self.assertEqual(cm.exception.code, code)

    def test_missing_table(self):
        db = FakeDB()
        db.rel_rows = []
        with self.assertRaises(fs.StoreFailure) as cm:
            fs.apply_source(*self.src, db.factory)
        self.assertEqual(cm.exception.code, "schema_missing")
        self.assertNotIn(fs.SQL_CREATE_TABLE, db.executed())   # apply never inits

    def test_incompatible_variants(self):
        def mutate_col(index, pos, value):
            def f(db):
                row = list(db.col_rows[index])
                row[pos] = value
                db.col_rows[index] = tuple(row)
            return f

        variants = {
            "view": lambda db: setattr(db, "rel_rows", [("v", "p")]),
            "partitioned": lambda db: setattr(db, "rel_rows", [("p", "p")]),
            "unlogged": lambda db: setattr(db, "rel_rows", [("r", "u")]),
            "temp": lambda db: setattr(db, "rel_rows", [("r", "t")]),
            "type": mutate_col(10, 1, "bigint"),
            "nullable": mutate_col(3, 2, False),
            "default": mutate_col(0, 3, True),
            "identity": mutate_col(10, 4, "a"),
            "generated": mutate_col(9, 5, "s"),
            "int_flag": mutate_col(2, 2, 1),
            "order": lambda db: db.col_rows.insert(0, db.col_rows.pop(1)),
            "extra": lambda db: db.col_rows.append(("extra", "text", False, False, "", "")),
            "missing": lambda db: db.col_rows.pop(),
            "pk_composite": lambda db: setattr(db, "pk_rows", [("snapshot_id",),
                                                               ("dataset",)]),
            "pk_missing": lambda db: setattr(db, "pk_rows", []),
            "pk_other": lambda db: setattr(db, "pk_rows", [("raw_sha256",)]),
        }
        for name, change in variants.items():
            with self.subTest(variant=name):
                db = FakeDB()
                change(db)
                self.expect(db, "schema_incompatible")


class InitTests(unittest.TestCase):
    def test_init_success(self):
        db = FakeDB()
        result = fs.init_schema(db.factory)
        self.assertEqual(tuple(sorted(result)), tuple(sorted(fs.SUCCESS_KEYS)))
        self.assertEqual(result["status"], "initialized")
        self.assertEqual(result["command"], "init")
        for key in ("dataset", "market", "expected_key", "observed_at", "snapshot_id",
                    "source_rows", "raw_bytes", "parser_sha256", "observation_basis"):
            self.assertIsNone(result[key])
        self.assertIs(result["database_applied"], True)
        self.assertIs(result["db_may_have_changed"], True)
        self.assertEqual(result["snapshots_inserted"], 0)
        self.assertEqual(db.executed(), [
            fs.SQL_SEARCH_PATH, fs.SQL_ISOLATION, fs.SQL_CREATE_SCHEMA, fs.SQL_CREATE_TABLE,
            fs.SQL_RELATION, fs.SQL_COLUMNS, fs.SQL_PRIMARY_KEY])
        conn = db.connections[0]
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (1, 0, 1))

    def test_init_ddl_failure(self):
        db = FakeDB()
        db.fail["ddl"] = FakeDBError("permission denied")
        with self.assertRaises(fs.StoreFailure) as cm:
            fs.init_schema(db.factory)
        self.assertEqual(cm.exception.code, "database_failed")
        self.assertIs(cm.exception.db_may_have_changed, True)
        self.assertIsNone(cm.exception.snapshot_id)
        self.assertEqual(db.connections[0].rollbacks, 1)

    def test_ddl_static(self):
        ddl = fs.SQL_CREATE_TABLE
        upper = ddl.upper()
        for word in ("DROP", "ALTER", "DEFAULT", "IDENTITY", "GENERATED", "EXTENSION",
                     "NOW(", "CURRENT_", "DIGEST", "SHA256(", "UNLOGGED", "TEMP"):
            self.assertNotIn(word, upper)
        self.assertTrue(ddl.startswith(
            "CREATE TABLE IF NOT EXISTS stock_observation.snapshot_v1 ("))
        self.assertEqual(fs.SQL_CREATE_SCHEMA, "CREATE SCHEMA IF NOT EXISTS stock_observation")
        cols = re.findall(r"^    ([a-z0-9_]+) (TEXT|INTEGER|BYTEA) NOT NULL,$", ddl, re.M)
        self.assertEqual([(n, t.lower()) for n, t in cols],
                         [(n, {"text": "text", "integer": "integer", "bytea": "bytea"}[t])
                          for n, t in fs.COLUMNS])
        self.assertIn("CONSTRAINT snapshot_v1_pkey PRIMARY KEY (snapshot_id)", ddl)
        checks = re.findall(r"CONSTRAINT (snapshot_v1_[a-z0-9_]+) CHECK", ddl)
        self.assertEqual(len(checks), 11)
        self.assertEqual(len(set(checks)), 11)
        for fragment in ("BETWEEN 1 AND 20000", "BETWEEN 1 AND 8388608",
                         "BETWEEN 1 AND 67108864", "BETWEEN 1 AND 16384",
                         "'caller-asserted'", "('revenue', 'valuation')",
                         "('twse', 'tpex')"):
            self.assertIn(fragment, ddl)
        self.assertNotIn("%", ddl)

    def test_sql_fully_qualified_and_parameterized(self):
        for name in dir(fs):
            if not name.startswith("SQL_"):
                continue
            sql = getattr(fs, name)
            if "snapshot_v1" in sql and name not in ("SQL_RELATION",):
                self.assertIn("stock_observation.snapshot_v1", sql)
            for table in re.findall(r"\b(?:FROM|JOIN|INTO)\s+([A-Za-z_][\w.]*)", sql):
                self.assertIn(".", table, name)
        self.assertEqual(fs.SQL_INSERT.count("%s"), 14)
        self.assertIn("ON CONFLICT (snapshot_id) DO NOTHING RETURNING snapshot_id",
                      fs.SQL_INSERT)
        self.assertNotIn("UPDATE", fs.SQL_INSERT.upper().replace("DO NOTHING", ""))
        self.assertEqual(fs.SQL_SELECT.count("%s"), 1)


class FailureLabelTests(unittest.TestCase):
    def test_store_failure_sanitizes(self):
        f = fs.StoreFailure("nonsense", db_may_have_changed="yes", snapshot_id="ABC")
        self.assertEqual((f.stage, f.code, f.exit_code), ("internal", "unexpected", 4))
        self.assertIs(f.db_may_have_changed, False)
        self.assertIsNone(f.snapshot_id)
        for code, (stage, exit_code) in fs.ERRORS.items():
            g = fs.StoreFailure(code)
            self.assertEqual((g.stage, g.exit_code), (stage, exit_code))
            self.assertIn(exit_code, (2, 3, 4, 130))


class CliTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.src, _ = self.source()

    def parse_err(self, err):
        lines = err.splitlines()
        self.assertEqual(len(lines), 1)
        obj = json.loads(lines[0])
        self.assertEqual(set(obj), ERROR_KEYS)
        self.assertEqual(obj["schema"], "fundamental-store-error/1")
        self.assertEqual(obj["status"], "error")
        self.assertEqual(fs.ERRORS[obj["code"]][0], obj["stage"])
        return obj

    def test_help(self):
        with mock.patch.object(fs, "_cli_connection_factory",
                               side_effect=AssertionError("env")):
            code, out, err = run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("usage:"))
        self.assertEqual(err, "")
        code, _out, err = run_cli(["--help"], stdout=BrokenStream())
        self.assertEqual(code, 4)
        obj = self.parse_err(err)
        self.assertIsNone(obj["command"])
        self.assertEqual(obj["code"], "output_failed")

    def test_strict_argv(self):
        good = cli_args("inspect", self.src)
        variants = [
            [], ["-h"], ["help"], ["inspect", "--help"], ["--help", "inspect"],
            ["init", "--help"], ["init", "x"], good[:-2], good + ["extra"],
            good + ["--dataset", "revenue"],
            [good[0], "--dataset=revenue"] + good[3:],
            [good[0], "--data", "revenue"] + good[3:],
            [good[0], "--input", good[4]] + good[3:],       # duplicate --input
            [good[0], "--unknown", "x"] + good[3:],
            ["INSPECT"] + good[1:],
            ["inspect", b"--dataset"] + good[2:],
        ]
        for argv in variants:
            with self.subTest(argv=argv[:3]):
                with mock.patch.object(fs, "_read_regular",
                                       side_effect=AssertionError("read")), \
                        mock.patch.object(fs, "_cli_connection_factory",
                                          side_effect=AssertionError("env")):
                    code, out, err = run_cli(argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                obj = self.parse_err(err)
                self.assertEqual(obj["code"], "invalid_argument")
                self.assertIs(obj["db_may_have_changed"], False)
                self.assertNotIn(self.tmp, err)

    def test_option_order_free(self):
        argv = cli_args("inspect", self.src)
        pairs = [argv[i:i + 2] for i in range(1, 13, 2)]
        reordered = ["inspect"] + [t for pair in reversed(pairs) for t in pair]
        code, out, _err = run_cli(reordered)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "prepared")

    def test_inspect_reads_no_env_and_no_driver(self):
        class NoEnv(dict):
            def __getitem__(self, key):
                raise AssertionError("env read")
            get = __contains__ = __iter__ = keys = items = __getitem__

        with mock.patch.dict(sys.modules), \
                mock.patch.object(fs.os, "environ", NoEnv()), \
                mock.patch.object(fs, "_cli_connection_factory",
                                  side_effect=AssertionError("env")):
            sys.modules.pop("psycopg2", None)
            code, out, err = run_cli(cli_args("inspect", self.src))
            self.assertNotIn("psycopg2", sys.modules)
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(out, canon(result).decode())
        self.assertEqual(result["command"], "inspect")
        self.assertNotIn(self.tmp, out)

    def test_inspect_output_failure(self):
        code, _out, err = run_cli(cli_args("inspect", self.src), stdout=BrokenStream())
        self.assertEqual(code, 4)
        obj = self.parse_err(err)
        self.assertEqual((obj["command"], obj["code"]), ("inspect", "output_failed"))
        self.assertIs(obj["db_may_have_changed"], False)
        self.assertTrue(fs._is_hex64(obj["snapshot_id"]))

    def with_factory(self, db):
        return mock.patch.object(fs, "_cli_connection_factory", lambda environ: db.factory)

    def test_apply_and_init_cli(self):
        db = FakeDB()
        with self.with_factory(db):
            code, out, err = run_cli(["init"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["status"], "initialized")
            code, out, err = run_cli(cli_args("apply", self.src))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["status"], "inserted")
            code, out, err = run_cli(cli_args("apply", self.src))
            self.assertEqual(json.loads(out)["status"], "already_present")

    def test_apply_output_failure_flags(self):
        db = FakeDB()
        with self.with_factory(db):
            code, _out, err = run_cli(cli_args("apply", self.src), stdout=BrokenStream())
        self.assertEqual(code, 4)
        obj = self.parse_err(err)
        self.assertIs(obj["db_may_have_changed"], True)
        self.assertEqual(len(db.committed), 1)
        db2 = FakeDB()
        with self.with_factory(db2):
            code, _out, err = run_cli(["init"], stdout=BrokenStream())
        self.assertEqual(code, 4)
        self.assertIs(self.parse_err(err)["db_may_have_changed"], True)

    def test_cli_exit_codes(self):
        cases = [
            ("connect", FakeDBError("x"), 3, "connect_failed"),
            ("select#1", FakeDBError("x"), 3, "database_failed"),
            ("commit", FakeDBError("x"), 3, "commit_failed"),
            ("select#1", KeyboardInterrupt(), 130, "interrupted"),
        ]
        for key, exc, exit_code, label in cases:
            with self.subTest(key=key, label=label):
                db = FakeDB()
                db.fail[key] = exc
                with self.with_factory(db):
                    code, out, err = run_cli(cli_args("apply", self.src))
                self.assertEqual(code, exit_code)
                self.assertEqual(out, "")
                obj = self.parse_err(err)
                self.assertEqual(obj["code"], label)
                self.assertEqual(obj["command"], "apply")
                self.assertIs(obj["db_may_have_changed"], True)
                self.assertTrue(fs._is_hex64(obj["snapshot_id"]))
        db = FakeDB()
        prep = fs._prepare(*self.src, fs._Ctx())
        row = list(prep.row())
        row[4] = "other"
        db.committed[prep.snapshot_id] = tuple(row)
        with self.with_factory(db):
            code, _out, err = run_cli(cli_args("apply", self.src))
        self.assertEqual(code, 2)
        self.assertEqual(self.parse_err(err)["code"], "identity_conflict")

    def test_interrupt_before_db(self):
        with mock.patch.object(fs, "_load_parser", side_effect=KeyboardInterrupt()), \
                self.with_factory(FakeDB()):
            code, _out, err = run_cli(cli_args("apply", self.src))
        self.assertEqual(code, 130)
        obj = self.parse_err(err)
        self.assertIs(obj["db_may_have_changed"], False)
        self.assertIsNone(obj["snapshot_id"])

    def test_masking_of_unexpected_and_tampered(self):
        with mock.patch.object(fs, "_prepare",
                               side_effect=RuntimeError("SECRET " + self.tmp)):
            code, _out, err = run_cli(cli_args("inspect", self.src))
        self.assertEqual(code, 4)
        self.assertNotIn("SECRET", err)
        self.assertEqual(self.parse_err(err)["code"], "unexpected")

        tampered = fs.StoreFailure("identity_conflict")
        tampered.exit_code_override = 0
        tampered._code = "made_up"
        with mock.patch.object(fs, "_prepare", side_effect=tampered):
            code, _out, err = run_cli(cli_args("inspect", self.src))
        self.assertEqual(code, 4)
        self.assertEqual(self.parse_err(err)["code"], "unexpected")

    def test_source_failure_cli(self):
        bad = (self.src[0], "0" * 64) + self.src[2:]
        code, out, err = run_cli(cli_args("inspect", bad))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        obj = self.parse_err(err)
        self.assertEqual(obj["code"], "source_hash_mismatch")
        self.assertIsNone(obj["snapshot_id"])


class EnvTests(TempDirMixin, unittest.TestCase):
    GOOD = {"POSTGRES_HOST": "db.placeholder.invalid", "POSTGRES_PORT": "5432",
            "POSTGRES_DB": "observation_db", "POSTGRES_USER": "observer",
            "POSTGRES_PASSWORD": "pw-not-real"}

    def fake_psycopg2(self, db, seen):
        module = types.ModuleType("psycopg2")

        def connect(*args, **kwargs):
            seen.append((args, kwargs, sorted(k for k in os.environ if k.startswith("PG"))))
            return db.factory()

        module.connect = connect
        return module

    def test_init_cli_connects_with_exact_kwargs(self):
        db, seen = FakeDB(), []
        env = dict(self.GOOD, PGHOST="elsewhere", PGOPTIONS="-c search_path=evil",
                   DATABASE_URL="postgres://x")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.dict(sys.modules, {"psycopg2": self.fake_psycopg2(db, seen)}):
            code, out, err = run_cli(["init"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(seen), 1)
        args, kwargs, pg_vars = seen[0]
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {"host": "db.placeholder.invalid", "port": 5432,
                                  "dbname": "observation_db", "user": "observer",
                                  "password": "pw-not-real", "connect_timeout": 5})
        self.assertEqual(pg_vars, [])
        self.assertNotIn("pw-not-real", out + err)

    def test_env_rejections(self):
        variants = []
        for key in fs.ENV_KEYS:
            missing = dict(self.GOOD)
            del missing[key]
            variants.append((missing, "env_missing"))
            variants.append((dict(self.GOOD, **{key: ""}), "env_invalid"))
            if key != "POSTGRES_PORT":
                variants.append((dict(self.GOOD, **{key: "a\rb"}), "env_invalid"))
                variants.append((dict(self.GOOD, **{key: "a\nb"}), "env_invalid"))
        for port in ("0", "65536", "054", "+5432", " 5432", "5432 ", "54a", "٥٤٣٢",
                     "99999999", "-1"):
            variants.append((dict(self.GOOD, POSTGRES_PORT=port), "env_invalid"))
        for env, code in variants:
            with self.subTest(env={k: v for k, v in env.items() if k != "POSTGRES_PASSWORD"}):
                db, seen = FakeDB(), []
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.dict(sys.modules,
                                        {"psycopg2": self.fake_psycopg2(db, seen)}), \
                        mock.patch.object(fs, "_read_regular",
                                          side_effect=AssertionError("read")):
                    rc, out, err = run_cli(["init"])
                self.assertEqual(rc, 2)
                obj = json.loads(err)
                self.assertEqual(obj["code"], code)
                self.assertIs(obj["db_may_have_changed"], False)
                self.assertEqual(seen, [])
                self.assertNotIn("pw-not-real", err)

    def test_nul_rejected_by_helper(self):
        with self.assertRaises(fs.StoreFailure) as cm:
            fs._read_postgres_env(dict(self.GOOD, POSTGRES_PASSWORD="a\x00b"))
        self.assertEqual(cm.exception.code, "env_invalid")

    def test_driver_missing(self):
        with mock.patch.dict(os.environ, self.GOOD, clear=True), \
                mock.patch.dict(sys.modules, {"psycopg2": None}):
            rc, _out, err = run_cli(["init"])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err)["code"], "driver_unavailable")

    def test_apply_env_checked_before_read(self):
        src, _ = self.source()
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(fs, "_read_regular", side_effect=AssertionError("read")):
            rc, _out, err = run_cli(cli_args("apply", src))
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err)["code"], "env_missing")


class StaticTests(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(HERE, name), "rb") as handle:
            return handle.read()

    def test_parser_pins(self):
        for name, pin in TASK_PINS.items():
            self.assertEqual(fs.PARSER_PINS[name], pin)
            self.assertEqual(hashlib.sha256(self.read(name)).hexdigest(), pin, name)
            self.assertLessEqual(len(self.read(name)), fs.PARSER_MAX_BYTES)

    def test_module_imports_stdlib_only(self):
        text = self.read("fundamental_store.py").decode("utf-8")
        imports = set(re.findall(r"^\s*import (\w+)", text, re.M))
        imports |= set(re.findall(r"^\s*from (\w+)", text, re.M))
        self.assertEqual(imports, {"datetime", "errno", "hashlib", "json", "os", "re",
                                   "stat", "sys", "types", "psycopg2"})
        self.assertRegex(text, r"\n        import psycopg2  #")   # lazy, indented
        for word in ("revenue_json", "valuation_json"):
            self.assertNotIn("import " + word, text)
        self.assertNotIn("importlib", text)
        self.assertNotIn("subprocess", text)
        self.assertNotIn("dotenv", text)

    def test_requirements_lock_unchanged(self):
        self.assertEqual(
            self.read("requirements.lock"),
            b"psycopg2-binary==2.9.13 --hash=sha256:"
            b"930e7e58b33a4f9c39e7532d7a40147925cf3372baed4229cbebe0cf3ba9ce6b\n")

    def test_dockerfile(self):
        docker = self.read("Dockerfile").decode("utf-8")
        reference = self.read("Dockerfile-reference").decode("utf-8")
        wheel = json.loads(self.read("wheel-manifest.json"))
        self.assertEqual(docker.splitlines()[0], reference.splitlines()[0])
        self.assertIn("@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e",
                      docker.splitlines()[0])
        copies = [line for line in docker.splitlines() if line.startswith("COPY ")]
        self.assertEqual(copies, [
            "COPY requirements.lock /tmp/requirements.lock",
            "COPY wheels/%s /tmp/wheels/%s" % (wheel["filename"], wheel["filename"]),
            "COPY fundamental_store.py /app/fundamental_store.py",
            "COPY revenue_json.py /app/revenue_json.py",
            "COPY valuation_json.py /app/valuation_json.py",
        ])
        self.assertIn("psycopg2_binary-2.9.13-cp311", wheel["filename"])
        run = [line for line in docker.splitlines() if line.startswith("RUN ")]
        self.assertEqual(len(run), 1)
        for flag in ("--network=none", "--no-index", "--require-hashes",
                     "--only-binary=:all:", "-r /tmp/requirements.lock"):
            self.assertIn(flag, run[0])
        self.assertIn("USER 1000:1000", docker)
        self.assertIn('CMD ["--help"]', docker)
        self.assertIn('ENTRYPOINT ["python", "-I", "-B", "/app/fundamental_store.py"]', docker)
        for forbidden in (".env", "test_", "ADD ", "curl", "wget"):
            self.assertNotIn(forbidden, docker)

    def test_env_example(self):
        text = self.read(".env.example").decode("ascii")
        pairs = [line.split("=", 1) for line in text.splitlines()
                 if line and not line.startswith("#")]
        env = dict(pairs)
        self.assertEqual(len(pairs), 5)
        self.assertEqual(tuple(sorted(env)), tuple(sorted(fs.ENV_KEYS)))
        self.assertEqual(env["POSTGRES_PORT"], "5432")
        self.assertTrue(all(env.values()))
        self.assertNotIn(env["POSTGRES_HOST"], ("localhost", "127.0.0.1", "stock-postgres"))
        self.assertIn("placeholder", env["POSTGRES_HOST"])
        fs._read_postgres_env(env)


if __name__ == "__main__":
    unittest.main()
