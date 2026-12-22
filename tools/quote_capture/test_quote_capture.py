"""Focused tests for quote_capture.py (author-written; NOT executed by the author).

IMPORTANT: every HTTP exchange here is a SYNTHETIC SIMULATION produced by fakes
that replace only ``quote_capture._new_connection`` and the two clock helpers.
Timestamps in these tests come from a deterministic fake clock; they are NOT real
acquisition times and nothing here validates a real TWSE/TPEX endpoint.  The real
pinned entry/parser/publisher are used for all data checks.  No network, database
or subprocess is used.
"""

import contextlib
import datetime
import hashlib
import http.client
import io
import itertools
import json
import os
import shutil
import ssl
import stat
import tempfile
import unittest
from unittest import mock

import quote_capture as qc

HERE = os.path.dirname(os.path.realpath(__file__))
REAL_NEW_CONNECTION = qc._new_connection  # captured before any test patches it
UTC = datetime.timezone.utc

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
TWSE_BODY = TWSE_TEXT.encode("utf-8")
TPEX_BODY = TPEX_TEXT.encode("utf-8")
UNIVERSE_RAW = b'[ "2330",\r\n  "6488" ]\r\n'  # CRLF on purpose: must be preserved
EVENT_ID = "11111111-1111-4111-8111-111111111111"
TWSE_HOST, TPEX_HOST = "www.twse.com.tw", "www.tpex.org.tw"
CSV_TYPE = "text/csv; charset=utf-8"
SENTINEL = "SENTINEL-SECRET-VALUE"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canon(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=True, indent=2,
                       allow_nan=False) + "\n").encode("ascii")


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def ts(seconds):
    base = datetime.datetime(2026, 3, 1, tzinfo=UTC)
    return (base + datetime.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


# --------------------------------------------------------------------------
# Synthetic HTTP / clock fakes
# --------------------------------------------------------------------------


class Clock:
    """One deterministic timeline; wall time is derived from the monotonic counter."""

    BASE = datetime.datetime(2026, 3, 1, tzinfo=UTC)

    def __init__(self):
        self.mono = 10 ** 12
        self.mono0 = self.mono
        self.skew = datetime.timedelta(0)

    def advance(self, seconds):
        self.mono += int(seconds * 1_000_000_000)

    def monotonic_ns(self):
        return self.mono

    def utc_now(self):
        micros = (self.mono - self.mono0) // 1000
        return self.BASE + datetime.timedelta(microseconds=micros) + self.skew


class Resp:
    def __init__(self, clock, body=b"", headers=None, status=200, chunks=None,
                 then_raise=None, read_cost=0.1, on_read=None):
        self.clock = clock
        self.status = status
        if headers is None:
            headers = [("Content-Type", CSV_TYPE), ("Content-Length", str(len(body)))]
        self.headers = headers
        self.chunks = iter([body] if chunks is None else chunks)
        self.pending = b""
        self.then_raise = then_raise
        self.read_cost = read_cost
        self.on_read = on_read
        self.reads = []
        self.closed = False
        self.handed_out = False

    def getheaders(self):
        return list(self.headers)

    def read1(self, n):
        self.reads.append(n)
        self.clock.advance(self.read_cost)
        if self.on_read is not None:
            self.on_read()
        if not self.pending:
            try:
                self.pending = next(self.chunks)
            except StopIteration:
                if self.then_raise is not None:
                    raise self.then_raise
                return b""
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def close(self):
        self.closed = True


class FakeSock:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)


class FakeConn:
    def __init__(self, net, host, resp):
        self.net, self.host, self.resp = net, host, resp
        self.requests = []
        self.sock = None
        self.closed = False

    def request(self, method, url, headers=None):
        self.requests.append((method, url, dict(headers or {})))
        self.net.clock.advance(self.net.request_cost)
        self.sock = FakeSock()

    def getresponse(self):
        self.net.clock.advance(self.net.response_cost)
        self.resp.handed_out = True
        return self.resp

    def close(self):
        self.closed = True
        self.net.clock.advance(self.net.close_cost)
        hook = self.net.on_close.get(self.host)
        if hook is not None:
            hook()


class Net:
    def __init__(self, clock):
        self.clock = clock
        self.responses = {}
        self.conns = []
        self.calls = []
        self.on_close = {}
        self.request_cost = self.response_cost = 0.25
        self.close_cost = 1.0

    def factory(self, host, timeout):
        self.calls.append((host, timeout))
        conn = FakeConn(self, host, self.responses[host])
        self.conns.append(conn)
        return conn

    def good(self):
        self.responses[TWSE_HOST] = Resp(self.clock, TWSE_BODY)
        self.responses[TPEX_HOST] = Resp(self.clock, TPEX_BODY)


# --------------------------------------------------------------------------
# Workspace / helpers
# --------------------------------------------------------------------------


class Workspace:
    def __init__(self, root, name="in", universe=UNIVERSE_RAW, mutate=None):
        self.dir = os.path.join(root, name)
        os.mkdir(self.dir)
        self.universe = universe
        self.request = {
            "schema": "quote-capture-request/1",
            "event": {"event_id": EVENT_ID, "source_date": "2025-01-02",
                      "revision": 1, "parent_event_id": None},
            "universe": {"path": "universe.json", "sha256": sha(universe)},
        }
        if mutate is not None:
            mutate(self.request)

    def write(self, raw=None):
        with open(os.path.join(self.dir, "universe.json"), "wb") as fh:
            fh.write(self.universe)
        self.raw = json.dumps(self.request, indent=1).encode() if raw is None else raw
        self.path = os.path.join(self.dir, "request.json")
        with open(self.path, "wb") as fh:
            fh.write(self.raw)
        self.sha = sha(self.raw)
        return self

    def argv(self, out, expected=None):
        return ["capture", "--request", self.path, "--expected-request-sha256",
                expected or self.sha, "--output", out, "--allow-network"]


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = qc.main(argv)
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qc-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.clock = Clock()
        self.net = Net(self.clock)
        self.net.good()
        for target, repl in (("_utc_now", self.clock.utc_now),
                             ("_monotonic_ns", self.clock.monotonic_ns),
                             ("_new_connection", self.net.factory)):
            patcher = mock.patch.object(qc, target, repl)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.assert_everything_closed)

    def assert_everything_closed(self):
        for conn in self.net.conns:
            self.assertTrue(conn.closed)
            if conn.resp.handed_out:
                self.assertTrue(conn.resp.closed)

    def out(self, name="out"):
        return os.path.join(self.tmp, name)

    def ws(self, name="in", **kw):
        return Workspace(self.tmp, name, **kw).write()

    def ok(self, ws, name="out"):
        code, out, err = run_main(ws.argv(self.out(name)))
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(out.count("\n"), 1)
        return json.loads(out)

    def expect_failure(self, argv, rc, code, stage=None, partial=False):
        got, out, err = run_main(argv)
        self.assertEqual((got, out), (rc, ""))
        self.assertEqual(err.count("\n"), 1)
        doc = json.loads(err)
        self.assertEqual(set(doc), {"schema", "command", "status", "stage", "code",
                                    "output_may_be_partial"})
        self.assertEqual(doc["schema"], "quote-capture-error/1")
        self.assertEqual(doc["code"], code)
        if stage is not None:
            self.assertEqual(doc["stage"], stage)
        self.assertIs(doc["output_may_be_partial"], partial)
        for secret in (self.tmp, SENTINEL):
            self.assertNotIn(secret, err)
        return doc

    def no_http_fail(self, ws, code, rc=2, stage=None, name="out", expected=None):
        self.expect_failure(ws.argv(self.out(name), expected), rc, code, stage)
        self.assertEqual(self.net.conns, [])
        self.assertFalse(os.path.lexists(self.out(name)))

    def twse_fail(self, resp, code, name="out", stage="twse"):
        self.net.responses[TWSE_HOST] = resp
        before = len(self.net.conns)
        self.expect_failure(self.ws_argv(name), 5, code, stage)
        self.assertEqual(len(self.net.conns), before + 1)  # tpex never contacted
        self.assertFalse(os.path.lexists(self.out(name)))

    def ws_argv(self, name):
        if not hasattr(self, "_ws"):
            self._ws = self.ws("shared")
        return self._ws.argv(self.out(name))


# --------------------------------------------------------------------------
# Success path
# --------------------------------------------------------------------------


class SuccessTests(Base):
    def test_exact_urls_headers_bytes_manifest_provenance(self):
        ws = self.ws()
        before = sorted(os.listdir(ws.dir))
        res = self.ok(ws)
        self.assertEqual([c.host for c in self.net.conns], [TWSE_HOST, TPEX_HOST])
        self.assertEqual([c[0] for c in self.net.calls], [TWSE_HOST, TPEX_HOST])
        self.assertTrue(all(c[1] == 30.0 for c in self.net.calls))
        headers = {"Accept": "text/csv", "Accept-Encoding": "identity",
                   "User-Agent": "stock-research-quote-capture/1"}
        self.assertEqual(self.net.conns[0].requests, [(
            "GET", "/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date=20250102",
            headers)])
        self.assertEqual(self.net.conns[1].requests, [(
            "GET", "/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date=2025/01/02",
            headers)])
        out = self.out()
        read = lambda n: read_bytes(os.path.join(out, n))
        self.assertEqual(sorted(os.listdir(out)),
                         ["manifest.json", "provenance.json", "tpex.txt", "twse.txt",
                          "universe.json"])
        self.assertEqual(read("universe.json"), UNIVERSE_RAW)
        self.assertEqual(read("twse.txt"), TWSE_BODY)
        self.assertEqual(read("tpex.txt"), TPEX_BODY)

        event = ws.request["event"]
        manifest = {
            "schema": "offline-quote-input/1",
            "event": dict(event, observed_at=ts(2.4)),  # second market completed (synthetic)
            "universe": ws.request["universe"],
            "markets": {
                "twse": {"path": "twse.txt", "encoding": "utf8", "sha256": sha(TWSE_BODY),
                         "text_sha256": sha(TWSE_TEXT.encode("utf-8"))},
                "tpex": {"path": "tpex.txt", "encoding": "utf8", "sha256": sha(TPEX_BODY),
                         "text_sha256": sha(TPEX_TEXT.encode("utf-8"))},
            },
        }
        self.assertEqual(read("manifest.json"), canon(manifest))
        prov = {
            "schema": "quote-capture-provenance/1", "mode": "http-capture",
            "observation_basis": "local-receive-clock", "request_sha256": ws.sha,
            "manifest_sha256": sha(canon(manifest)), "original_published_at": None,
            "markets": {
                "twse": {
                    "profile": "twse-csv-mi-index/1",
                    "url": "https://www.twse.com.tw/exchangeReport/MI_INDEX"
                           "?response=csv&type=ALLBUT0999&date=20250102",
                    "started_at": ts(0), "completed_at": ts(0.7), "elapsed_ns": 700_000_000,
                    "status": 200, "content_type": "text/csv",
                    "body_sha256": sha(TWSE_BODY), "body_bytes": len(TWSE_BODY)},
                "tpex": {
                    "profile": "tpex-csv-daily-quotes/1",
                    "url": "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
                           "?id=&response=csv&date=2025/01/02",
                    "started_at": ts(1.7), "completed_at": ts(2.4), "elapsed_ns": 700_000_000,
                    "status": 200, "content_type": "text/csv",
                    "body_sha256": sha(TPEX_BODY), "body_bytes": len(TPEX_BODY)},
            },
            "claims": {"historical_availability_verified": False,
                       "source_authenticity_verified": False, "production_deployed": False},
        }
        self.assertEqual(read("provenance.json"), canon(prov))
        self.assertEqual(set(res), {"schema", "command", "status", "request_sha256",
                                    "manifest_sha256", "provenance_sha256", "prepared",
                                    "parser_report", "claims"})
        self.assertEqual((res["schema"], res["command"], res["status"]),
                         ("quote-capture-result/1", "capture", "created"))
        self.assertEqual(res["manifest_sha256"], sha(canon(manifest)))
        self.assertEqual(res["provenance_sha256"], sha(canon(prov)))
        self.assertEqual(res["prepared"]["submitted"], 2)
        self.assertEqual(res["parser_report"]["selected_rows"], 2)
        self.assertFalse(any(res["claims"].values()))
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode) & ~0o700, 0)
        self.assertEqual(sorted(os.listdir(ws.dir)), before)

    def test_allowed_content_types_are_normalized(self):
        for i, ctype in enumerate(("text/csv", "TEXT/CSV; Charset=UTF-8",
                                   'application/csv; charset="utf8"', "text/plain",
                                   "application/octet-stream ; charset = utf-8")):
            self.net.responses[TWSE_HOST] = Resp(self.clock, TWSE_BODY, [
                ("content-type", ctype), ("Content-Length", str(len(TWSE_BODY)))])
            self.ok(self.ws("in%d" % i), "out%d" % i)
            prov = json.loads(read_bytes(os.path.join(self.out("out%d" % i), "provenance.json")))
            self.assertEqual(prov["markets"]["twse"]["content_type"],
                             ctype.split(";")[0].strip().lower())
            self.net.responses[TPEX_HOST] = Resp(self.clock, TPEX_BODY)

    def test_chunked_and_no_length_bodies(self):
        pieces = [TWSE_BODY[i:i + 100] for i in range(0, len(TWSE_BODY), 100)]
        self.net.responses[TWSE_HOST] = Resp(
            self.clock, headers=[("Content-Type", "text/csv"),
                                 ("Transfer-Encoding", "chunked")], chunks=pieces)
        self.net.responses[TPEX_HOST] = Resp(
            self.clock, TPEX_BODY, headers=[("Content-Type", "text/csv")])
        self.ok(self.ws())
        self.assertEqual(read_bytes(os.path.join(self.out(), "twse.txt")), TWSE_BODY)
        self.assertTrue(all(n <= 64 * 1024 for r in self.net.responses.values() for n in r.reads))

    def test_poisoned_environment_is_unused(self):
        env = {k: SENTINEL for k in (
            "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "HTTP_PROXY", "SSL_CERT_FILE",
            "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "POSTGRES_HOST", "POSTGRES_PASSWORD",
            "PGHOST", "DATABASE_URL", "TZ")}
        with mock.patch.dict(os.environ, env):
            self.ok(self.ws())
            for key in env:
                self.assertEqual(os.environ[key], SENTINEL)
        self.assertEqual(self.net.calls, [(TWSE_HOST, 30.0), (TPEX_HOST, 30.0)])
        for conn in self.net.conns:
            self.assertEqual(sorted(conn.requests[0][2]),
                             ["Accept", "Accept-Encoding", "User-Agent"])

    def test_real_connection_factory_is_stdlib_https_without_connecting(self):
        real = REAL_NEW_CONNECTION("www.twse.com.tw", 30.0)  # constructs only; no connect
        try:
            self.assertIsInstance(real, http.client.HTTPSConnection)
            self.assertEqual((real.host, real.port, real.timeout), (TWSE_HOST, 443, 30.0))
            self.assertIsNone(real.sock)
            self.assertEqual(real._context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(real._context.check_hostname)
        finally:
            real.close()

    def test_real_factory_ignores_ca_and_keylog_environment(self):
        keylog = os.path.join(self.tmp, "keylog")
        env = {"SSL_CERT_FILE": os.path.join(self.tmp, "no-such-file"),
               "SSL_CERT_DIR": os.path.join(self.tmp, "no-such-dir"),
               "SSLKEYLOGFILE": keylog}
        with mock.patch.dict(os.environ, env):
            real = REAL_NEW_CONNECTION(TWSE_HOST, 30.0)  # constructs only; no connect
            try:
                context = real._context
                self.assertGreater(context.cert_store_stats()["x509_ca"], 0)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(context.check_hostname)
                self.assertIsNone(context.keylog_filename)
                self.assertIsNone(real.sock)
            finally:
                real.close()
        self.assertFalse(os.path.lexists(keylog))


# --------------------------------------------------------------------------
# Rejections before any HTTP
# --------------------------------------------------------------------------


class NoHttpTests(Base):
    def test_usage_errors_do_not_load_anything_or_request(self):
        ws = self.ws()
        good = ws.argv(self.out())
        cases = [
            [], ["capture"], good[:-1],  # missing --allow-network
            good + ["--allow-network"], good + ["--output", self.out("x")],
            ["capture", "--req", ws.path] + good[3:],
            ["capture", "--request=" + ws.path] + good[3:],
            good + ["--proxy", "x"], ["build"] + good[1:], good + ["extra"],
            ["capture", "--allow-network=1"] + good[1:-1],
        ]
        with mock.patch.object(qc, "_load_bundle", side_effect=AssertionError("loaded")):
            for argv in cases:
                self.expect_failure(argv, 2, "usage_error", "arguments")
        self.assertEqual(self.net.conns, [])
        self.assertFalse(os.path.lexists(self.out()))

    def test_help_is_network_and_bundle_free(self):
        with mock.patch.object(qc, "_load_bundle", side_effect=AssertionError("loaded")):
            for argv in (["--help"], ["-h"], ["capture", "--help"]):
                code, out, err = run_main(argv)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("--allow-network", out)
        self.assertEqual(self.net.conns, [])

    def test_request_rejections(self):
        def mutator(fn):
            return lambda req: fn(req)

        cases = [
            ("schema_invalid", lambda r: r.update(extra=1)),
            ("schema_invalid", lambda r: r.update(schema="quote-capture-request/2")),
            ("schema_invalid", lambda r: r.pop("universe")),
            ("schema_invalid", lambda r: r["event"].update(observed_at=ts(0))),
            ("schema_invalid", lambda r: r["event"].pop("revision")),
            ("schema_invalid", lambda r: r["event"].update(source_date="2025-02-30")),
            ("schema_invalid", lambda r: r["event"].update(source_date="2008-12-31")),
            ("schema_invalid", lambda r: r["event"].update(event_id="NOT-A-UUID-" + SENTINEL)),
            ("schema_invalid", lambda r: r["event"].update(revision=2)),
            ("schema_invalid", lambda r: r["universe"].update(path="other.json")),
            ("schema_invalid", lambda r: r["universe"].update(extra=1)),
        ]
        for i, (code, fn) in enumerate(cases):
            ws = self.ws("c%d" % i, mutate=mutator(fn))
            self.no_http_fail(ws, code, stage="request", name="o%d" % i)
        for i, raw in enumerate((b"{not json", b'{"schema":1,"schema":2}', b"\xef\xbb\xbf{}")):
            ws = Workspace(self.tmp, "j%d" % i).write(raw)
            self.no_http_fail(ws, "json_invalid", stage="request", name="oj%d" % i)
        ws = Workspace(self.tmp, "big").write(b" " * (64 * 1024 + 1))
        self.no_http_fail(ws, "file_too_large", stage="request", name="obig")

    def test_hash_rejections_happen_before_json(self):
        ws = self.ws()
        self.no_http_fail(ws, "hash_mismatch", stage="request", expected="0" * 64)
        self.no_http_fail(ws, "hash_format_invalid", stage="arguments", expected="ABC")
        bad = Workspace(self.tmp, "bad").write(b"{not json")
        self.no_http_fail(bad, "hash_mismatch", stage="request", expected=sha(b"other"))

    def test_universe_rejections(self):
        ws = self.ws("u1")
        with open(os.path.join(ws.dir, "universe.json"), "wb") as fh:
            fh.write(UNIVERSE_RAW + b" ")
        self.no_http_fail(ws, "hash_mismatch", stage="universe", name="o1")
        os.remove(os.path.join(ws.dir, "universe.json"))
        self.no_http_fail(ws, "file_unreadable", stage="universe", name="o2")
        for i, raw in enumerate((b'["abc"]', b"[]", b'["2330","2330"]', b"{}")):
            ws = self.ws("u%d" % (i + 3), universe=raw)
            self.no_http_fail(ws, "universe_invalid", stage="universe", name="o%d" % (i + 3))

    def test_pin_tamper_detected_before_http(self):
        def variant(name, relpath):
            dst = os.path.join(self.tmp, name)
            os.mkdir(dst)
            for f in ("quote_capture.py", "quote_bundle.py", "offline_ingest.py"):
                shutil.copy(os.path.join(HERE, f), dst)
            shutil.copytree(os.path.join(HERE, "dependencies"), os.path.join(dst, "dependencies"))
            with open(os.path.join(dst, relpath), "ab") as fh:
                fh.write(b"\n# tampered\n")
            return dst
        ws = self.ws()
        for name, rel in (("t1", "quote_bundle.py"), ("t2", "offline_ingest.py"),
                          ("t3", "dependencies/quotes.py")):
            with mock.patch.object(qc, "SCRIPT_DIR", variant(name, rel)):
                self.no_http_fail(ws, "dependency_hash_mismatch", stage="dependencies",
                                  name="o" + name)
        # missing bundle file
        empty = os.path.join(self.tmp, "empty")
        os.mkdir(empty)
        with mock.patch.object(qc, "SCRIPT_DIR", empty):
            self.no_http_fail(ws, "file_unreadable", stage="dependencies", name="o4")

    def test_existing_target_and_missing_parent_preflight(self):
        ws = self.ws()
        keep = self.out("dir")
        os.mkdir(keep)
        with open(os.path.join(keep, "keep.txt"), "wb") as fh:
            fh.write(b"mine")
        with open(self.out("file"), "wb") as fh:
            fh.write(b"mine")
        os.symlink(os.path.join(self.tmp, "nowhere"), self.out("dangling"))
        for name in ("dir", "file", "dangling"):
            self.expect_failure(ws.argv(self.out(name)), 3, "output_exists", "output")
        self.assertEqual(os.listdir(keep), ["keep.txt"])
        self.assertEqual(read_bytes(os.path.join(keep, "keep.txt")), b"mine")
        self.assertEqual(read_bytes(self.out("file")), b"mine")
        self.assertTrue(os.path.islink(self.out("dangling")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nowhere")))
        self.expect_failure(ws.argv(os.path.join(self.tmp, "missing", "out")), 3,
                            "output_parent_missing", "output")
        self.expect_failure(ws.argv(self.out("file") + "/sub"), 3,
                            "output_parent_missing", "output")
        self.assertEqual(self.net.conns, [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "missing")))


# --------------------------------------------------------------------------
# HTTP reader contract (synthetic responses)
# --------------------------------------------------------------------------


class HttpContractTests(Base):
    def body_resp(self, headers, body=TWSE_BODY, **kw):
        return Resp(self.clock, body, headers, **kw)

    def test_statuses(self):
        for i, status in enumerate((301, 302, 307, 204, 404, 429, 500, "200", True)):
            self.twse_fail(self.body_resp([("Content-Type", "text/csv"),
                                           ("Location", "https://x/")], status=status),
                           "status_rejected", name="o%d" % i)

    def test_header_rejections(self):
        ct = ("Content-Type", "text/csv")
        cases = [
            ([], "content_type_rejected"),
            ([("Content-Type", "text/html; charset=utf-8")], "content_type_rejected"),
            ([("Content-Type", "application/json")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=big5")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=utf-8; x=1")], "content_type_rejected"),
            ([("Content-Type", "text/csv; boundary=x")], "content_type_rejected"),
            ([("Content-Type", "text/csv;")], "content_type_rejected"),
            ([ct, ("content-type", "text/csv")], "header_duplicate"),
            ([ct, ("Content-Length", "4"), ("content-length", "4")], "header_duplicate"),
            ([ct, ("Content-Encoding", "identity"), ("content-encoding", "identity")],
             "header_duplicate"),
            ([ct, ("Transfer-Encoding", "chunked"), ("transfer-encoding", "chunked")],
             "header_duplicate"),
            ([ct, ("Content-Encoding", "gzip")], "content_encoding_rejected"),
            ([ct, ("Content-Encoding", "br")], "content_encoding_rejected"),
            ([ct, ("Transfer-Encoding", "gzip")], "transfer_encoding_rejected"),
            ([ct, ("Transfer-Encoding", "chunked"), ("Content-Length", "4")],
             "transfer_encoding_rejected"),
            ([ct, ("Content-Length", "-1")], "content_length_invalid"),
            ([ct, ("Content-Length", "+4")], "content_length_invalid"),
            ([ct, ("Content-Length", "04")], "content_length_invalid"),
            ([ct, ("Content-Length", "1e3")], "content_length_invalid"),
            ([ct, ("Content-Length", "")], "content_length_invalid"),
            ([ct, ("Content-Length", str(8 * 1024 * 1024 + 1))], "body_too_large"),
        ]
        for i, (headers, code) in enumerate(cases):
            resp = self.body_resp(headers)
            self.twse_fail(resp, code, name="o%d" % i)
            self.assertEqual(resp.reads, [], headers)  # rejected before reading the body

    def test_body_rejections(self):
        ct = ("Content-Type", "text/csv")
        self.twse_fail(self.body_resp([ct, ("Content-Length", "0")], b""), "body_empty", "e1")
        self.twse_fail(self.body_resp([ct], b""), "body_empty", "e2")
        self.twse_fail(self.body_resp([ct, ("Content-Length", "999999")], b"abc"),
                       "body_incomplete", "e3")
        self.twse_fail(self.body_resp([ct, ("Content-Length", "2")], b"abc"),
                       "body_incomplete", "e4")
        self.twse_fail(self.body_resp([ct, ("Transfer-Encoding", "chunked")], b"x",
                                      then_raise=http.client.IncompleteRead(b"x")),
                       "transport_failed", "e5")
        self.twse_fail(self.body_resp([ct], b"x", then_raise=ConnectionResetError()),
                       "transport_failed", "e6")
        self.twse_fail(self.body_resp([ct], b"x", then_raise=TimeoutError()), "timeout", "e7")
        endless = Resp(self.clock, headers=[ct], chunks=itertools.repeat(b"x" * 65536),
                       read_cost=0.0)
        self.twse_fail(endless, "body_too_large", "e8")
        self.assertLessEqual(max(endless.reads), 64 * 1024)
        self.assertLessEqual(len(endless.reads), 8 * 1024 * 1024 // 65536 + 1)
        self.twse_fail(self.body_resp([ct], None, chunks=[bytearray(b"abc")]),
                       "transport_failed", "e9")

    def test_invalid_utf8_is_rejected_before_output(self):
        self.net.responses[TPEX_HOST] = Resp(self.clock, b"\xff\xfe\x00bad")
        self.expect_failure(self.ws().argv(self.out()), 2, "utf8_invalid", "decode")
        self.assertFalse(os.path.lexists(self.out()))

    def test_second_market_failure_creates_no_output(self):
        for i, resp in enumerate((Resp(self.clock, TPEX_BODY, status=500),
                                  Resp(self.clock, b"", [("Content-Type", "text/html")]))):
            self.net.good()  # fresh twse response each round
            self.net.responses[TPEX_HOST] = resp
            self.expect_failure(self.ws("in%d" % i).argv(self.out("o%d" % i)), 5,
                                "status_rejected" if i == 0 else "content_type_rejected",
                                "tpex")
            self.assertFalse(os.path.lexists(self.out("o%d" % i)))
        self.assertEqual(len(self.net.conns), 4)

    def test_interrupt_closes_and_reports_130(self):
        self.net.responses[TWSE_HOST] = self.body_resp(
            [("Content-Type", "text/csv")], b"", chunks=[], then_raise=KeyboardInterrupt())
        self.expect_failure(self.ws().argv(self.out()), 130, "interrupted", "twse")
        self.assertFalse(os.path.lexists(self.out()))
        self.assertEqual(len(self.net.conns), 1)

    def test_actual_parser_date_mismatch_creates_no_output(self):
        def later(r):
            r["event"]["source_date"] = "2025-01-03"
        self.parse_fail(self.ws(mutate=later), self.out())
        self.assertFalse(os.path.lexists(self.out()))
        self.assertEqual(len(self.net.conns), 2)

    def parse_fail(self, ws, out):
        """Real pinned parser rejection (exact parse_* subcode is the parser's)."""
        rc, stdout, err = run_main(ws.argv(out))
        doc = json.loads(err)
        self.assertEqual((rc, stdout, doc["stage"], doc["command"]), (2, "", "parse", "capture"))
        self.assertTrue(doc["code"].startswith("parse_"), doc["code"])
        self.assertIs(doc["output_may_be_partial"], False)

    def test_date_boundary(self):
        def at(day):
            return lambda r: r["event"].update(source_date=day)
        self.no_http_fail(self.ws("a", mutate=at("2008-12-31")), "schema_invalid",
                          stage="request")
        # 2009-01-01 is accepted by request validation, so HTTP is attempted; the
        # fixture CSV is dated 2025-01-02, so the pinned parser then rejects it.
        self.parse_fail(self.ws("b", mutate=at("2009-01-01")), self.out("b-out"))
        self.assertEqual(self.net.conns[0].requests[0][1].rsplit("=", 1)[1], "20090101")
        self.assertEqual(self.net.conns[1].requests[0][1].rsplit("=", 1)[1], "2009/01/01")

    def test_no_selected_rows_creates_no_output(self):
        self.expect_failure(self.ws(universe=b'["999999"]').argv(self.out()), 2,
                            "no_selected_rows", "prepare")
        self.assertFalse(os.path.lexists(self.out()))


# --------------------------------------------------------------------------
# Clock behavior (deterministic injected clocks)
# --------------------------------------------------------------------------


class ClockTests(Base):
    def test_socket_timeout_tracks_remaining_budget(self):
        self.net.request_cost = 40.0
        self.net.close_cost = 0.0
        self.ok(self.ws())
        for conn in self.net.conns:
            self.assertEqual(conn.sock.timeouts[0], 20.0)
            self.assertTrue(all(0 < t <= 20.0 for t in conn.sock.timeouts))
        self.assertEqual(self.net.calls[0][1], 30.0)

    def test_budget_exceeded_checks(self):
        self.net.request_cost = 61.0  # after the blocking request phase
        resp = Resp(self.clock, TWSE_BODY)
        self.twse_fail(resp, "budget_exceeded", "o1")
        self.assertEqual(resp.reads, [])
        self.net.request_cost = 0.25
        self.twse_fail(Resp(self.clock, TWSE_BODY, read_cost=61.0), "budget_exceeded", "o2")
        slow_header = 59.9  # per-market budget is soft: just inside is accepted
        self.net.response_cost = slow_header - 0.25
        self.net.responses[TWSE_HOST] = Resp(self.clock, TWSE_BODY, read_cost=0.0)
        self.net.responses[TPEX_HOST] = Resp(self.clock, TPEX_BODY, read_cost=0.0)
        self.ok(self.ws(), "o3")

    def test_monotonic_going_backwards_is_rejected(self):
        step = lambda: setattr(self.clock, "mono", self.clock.mono - 5_000_000_000)
        self.twse_fail(Resp(self.clock, TWSE_BODY, on_read=step), "clock_invalid", "o1")

    def test_wall_clock_backwards_within_and_between_markets(self):
        back = lambda: setattr(self.clock, "skew", datetime.timedelta(seconds=-10))
        self.twse_fail(Resp(self.clock, TWSE_BODY, on_read=back), "clock_backward", "o1")
        self.clock.skew = datetime.timedelta(0)
        self.net.good()
        self.net.on_close[TWSE_HOST] = back  # step back in the gap between the markets
        self.expect_failure(self.ws().argv(self.out("o2")), 5, "clock_backward", "tpex")
        self.assertFalse(os.path.lexists(self.out("o2")))

    def test_malformed_wall_clock_values(self):
        naive = datetime.datetime(2026, 3, 1)
        plus8 = datetime.datetime(2026, 3, 1, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        for i, value in enumerate((naive, plus8, "2026-03-01T00:00:00Z", 5, None)):
            with mock.patch.object(qc, "_utc_now", lambda v=value: v):
                self.expect_failure(self.ws("in%d" % i).argv(self.out("o%d" % i)), 5,
                                    "clock_invalid", "twse")
        with mock.patch.object(qc, "_monotonic_ns", lambda: 1.5):
            self.expect_failure(self.ws("inf").argv(self.out("of")), 5, "clock_invalid", "twse")
        self.assertEqual(self.net.conns, [])

    def test_observation_time_is_local_clock_not_server_or_requested_date(self):
        self.net.responses[TWSE_HOST] = Resp(self.clock, TWSE_BODY, [
            ("Content-Type", CSV_TYPE), ("Content-Length", str(len(TWSE_BODY))),
            ("Date", "Thu, 02 Jan 2025 08:00:00 GMT")])
        self.ok(self.ws())
        manifest = json.loads(read_bytes(os.path.join(self.out(), "manifest.json")))
        self.assertEqual(manifest["event"]["observed_at"], ts(2.4))
        self.assertNotIn("2025", manifest["event"]["observed_at"])


# --------------------------------------------------------------------------
# Publication / output failure semantics
# --------------------------------------------------------------------------


class PublicationTests(Base):
    def test_race_on_reservation_is_rejected_without_touching_target(self):
        self.net.on_close[TPEX_HOST] = lambda: os.mkdir(self.out())  # appears after HTTP
        self.expect_failure(self.ws().argv(self.out()), 3, "output_exists", "output",
                            partial=False)
        self.assertEqual(os.listdir(self.out()), [])

    def test_publish_failure_leaves_partial_true_and_nothing_deleted(self):
        with mock.patch("os.link", side_effect=OSError("injected")):
            self.expect_failure(self.ws().argv(self.out()), 3, "output_failed", "output",
                                partial=True)
        names = sorted(os.listdir(self.out()))
        self.assertNotIn("manifest.json", names)
        self.assertIn(".manifest.pending", names)
        self.assertEqual(read_bytes(os.path.join(self.out(), "twse.txt")), TWSE_BODY)

    def test_stdout_failure_after_publication_reports_partial_true(self):
        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                raise OSError("closed")

        ws = self.ws()
        err = io.StringIO()
        with contextlib.redirect_stdout(Broken()), contextlib.redirect_stderr(err):
            code = qc.main(ws.argv(self.out()))
        self.assertEqual(code, 4)
        doc = json.loads(err.getvalue())
        self.assertEqual((doc["code"], doc["stage"], doc["output_may_be_partial"]),
                         ("output_failed", "output", True))
        self.assertEqual(sorted(os.listdir(self.out())),
                         ["manifest.json", "provenance.json", "tpex.txt", "twse.txt",
                          "universe.json"])

    def test_no_secret_or_response_echo_in_errors(self):
        self.net.responses[TWSE_HOST] = Resp(
            self.clock, SENTINEL.encode(), [("Content-Type", "text/html"),
                                            ("X-Secret", SENTINEL)], status=500)
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": SENTINEL, "POSTGRES_PASSWORD": SENTINEL}):
            self.expect_failure(self.ws().argv(self.out(SENTINEL)), 5, "status_rejected", "twse")
        self.assertFalse(os.path.lexists(self.out(SENTINEL)))


if __name__ == "__main__":
    unittest.main()
