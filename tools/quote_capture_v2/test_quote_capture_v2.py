"""Focused tests for quote_capture_v2.py (author-written; NOT executed by the author).

IMPORTANT: every HTTP exchange here is a SYNTHETIC SIMULATION produced by fakes
that replace only ``quote_capture_v2._new_connection`` and the two clock helpers.
Timestamps come from a deterministic fake clock; they are NOT real acquisition
times and nothing here validates a real TWSE/TPEX endpoint.  The real pinned
entry, parser, publisher and shared wire codec are used for all data checks.
No network, database, shell or subprocess is used.  Request counts come from the
fake connection factory and fake responses (the real call contract), not from
assumptions about how modules are loaded.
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

import quote_capture_v2 as qc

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
TWSE_UTF8 = TWSE_TEXT.encode("utf-8")
TPEX_UTF8 = TPEX_TEXT.encode("utf-8")
TWSE_CP950 = TWSE_TEXT.encode("cp950")  # strict: the synthetic fixture is CP950-encodable
TPEX_CP950 = TPEX_TEXT.encode("cp950")
UNIVERSE_RAW = b'[ "2330",\r\n  "6488" ]\r\n'  # CRLF on purpose: must be preserved
EVENT_ID = "11111111-1111-4111-8111-111111111111"
TWSE_HOST, TPEX_HOST = "www.twse.com.tw", "www.tpex.org.tw"
UTF8_TYPE = "text/csv; charset=utf-8"
MS950_TYPE = "text/csv; charset=ms950"
SENTINEL = "SENTINEL-SECRET-VALUE"
SEVEN_FILES = ["manifest.json", "provenance.json", "tpex.http.bin", "tpex.txt",
               "twse.http.bin", "twse.txt", "universe.json"]
RECORD_KEYS = {"profile", "url", "started_at", "completed_at", "elapsed_ns", "status",
               "content_type_header", "content_type", "charset", "codec", "wire_path",
               "wire_sha256", "wire_bytes", "text_path", "text_sha256", "text_bytes"}
TWSE_URL = ("https://www.twse.com.tw/exchangeReport/MI_INDEX"
            "?response=csv&type=ALLBUT0999&date=20250102")
TPEX_URL = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
            "?id=&response=csv&date=2025/01/02")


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
            headers = [("Content-Type", UTF8_TYPE), ("Content-Length", str(len(body)))]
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
        self.responses[TWSE_HOST] = Resp(self.clock, TWSE_UTF8)
        self.responses[TPEX_HOST] = Resp(self.clock, TPEX_UTF8)

    def serve(self, twse=(TWSE_UTF8, UTF8_TYPE), tpex=(TPEX_UTF8, UTF8_TYPE)):
        for host, (body, ctype) in ((TWSE_HOST, twse), (TPEX_HOST, tpex)):
            self.responses[host] = Resp(self.clock, body, [
                ("Content-Type", ctype), ("Content-Length", str(len(body)))])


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
        self.tmp = tempfile.mkdtemp(prefix="qc2-test-")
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

    def read_out(self, name, out="out"):
        return read_bytes(os.path.join(self.out(out), name))

    def expect_failure(self, argv, rc, code, stage=None, partial=False):
        got, out, err = run_main(argv)
        self.assertEqual((got, out), (rc, ""))
        self.assertEqual(err.count("\n"), 1)
        doc = json.loads(err)
        self.assertEqual(set(doc), {"schema", "command", "status", "stage", "code",
                                    "output_may_be_partial"})
        self.assertEqual(doc["schema"], "quote-capture-error/2")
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

    def decode_fail(self, twse=None, tpex=None, code="decode_failed", name="out", rc=2):
        """Both markets are fetched, then normalization rejects; nothing is published."""
        self.net.serve(twse or (TWSE_UTF8, UTF8_TYPE), tpex or (TPEX_UTF8, UTF8_TYPE))
        before = len(self.net.conns)
        self.expect_failure(self.ws("w" + name).argv(self.out(name)), rc, code, "decode")
        self.assertEqual(len(self.net.conns), before + 2)
        self.assertFalse(os.path.lexists(self.out(name)))


def expected_record(market, started, completed, ctype_header, mime, charset, codec,
                    wire, text):
    profile, url = (("twse-csv-mi-index/2", TWSE_URL) if market == "twse"
                    else ("tpex-csv-daily-quotes/2", TPEX_URL))
    return {
        "profile": profile, "url": url, "started_at": ts(started),
        "completed_at": ts(completed), "elapsed_ns": int(round((completed - started) * 1e9)),
        "status": 200, "content_type_header": ctype_header, "content_type": mime,
        "charset": charset, "codec": codec, "wire_path": market + ".http.bin",
        "wire_sha256": sha(wire), "wire_bytes": len(wire), "text_path": market + ".txt",
        "text_sha256": sha(text), "text_bytes": len(text),
    }


# --------------------------------------------------------------------------
# Success path
# --------------------------------------------------------------------------


class SuccessTests(Base):
    def check_bundle(self, ws, res, twse_wire, tpex_wire, twse_hdr, tpex_hdr, twse_cs, tpex_cs,
                     out="out"):
        names = sorted(os.listdir(self.out(out)))
        self.assertEqual(names, SEVEN_FILES)
        rd = lambda n: self.read_out(n, out)
        twse_text, tpex_text = TWSE_TEXT.encode("utf-8"), TPEX_TEXT.encode("utf-8")
        self.assertEqual(rd("universe.json"), UNIVERSE_RAW)
        self.assertEqual(rd("twse.http.bin"), twse_wire)  # exact wire bytes
        self.assertEqual(rd("tpex.http.bin"), tpex_wire)
        self.assertEqual(rd("twse.txt"), twse_text)  # normalized UTF-8
        self.assertEqual(rd("tpex.txt"), tpex_text)
        manifest = {
            "schema": "offline-quote-input/1",
            "event": dict(ws.request["event"], observed_at=ts(2.4)),
            "universe": ws.request["universe"],
            "markets": {
                "twse": {"path": "twse.txt", "encoding": "utf8", "sha256": sha(twse_text),
                         "text_sha256": sha(twse_text)},
                "tpex": {"path": "tpex.txt", "encoding": "utf8", "sha256": sha(tpex_text),
                         "text_sha256": sha(tpex_text)},
            },
        }
        self.assertEqual(rd("manifest.json"), canon(manifest))
        prov = {
            "schema": "quote-capture-provenance/2", "mode": "http-capture",
            "observation_basis": "local-receive-clock", "request_sha256": ws.sha,
            "manifest_sha256": sha(canon(manifest)), "original_published_at": None,
            "markets": {
                "twse": expected_record("twse", 0, 0.7, twse_hdr, "text/csv", twse_cs[0],
                                        twse_cs[1], twse_wire, twse_text),
                "tpex": expected_record("tpex", 1.7, 2.4, tpex_hdr, "text/csv", tpex_cs[0],
                                        tpex_cs[1], tpex_wire, tpex_text),
            },
            "claims": {"historical_availability_verified": False,
                       "source_authenticity_verified": False, "production_deployed": False},
        }
        self.assertEqual(rd("provenance.json"), canon(prov))
        loaded = json.loads(rd("provenance.json"))
        self.assertEqual(list(loaded), sorted(loaded))
        self.assertEqual(set(loaded), {"schema", "mode", "observation_basis", "request_sha256",
                                       "manifest_sha256", "original_published_at", "markets",
                                       "claims"})
        for record in loaded["markets"].values():
            self.assertEqual(set(record), RECORD_KEYS)
            self.assertNotIn("body_sha256", record)
        self.assertEqual(set(res), {"schema", "command", "status", "request_sha256",
                                    "manifest_sha256", "provenance_sha256", "prepared",
                                    "parser_report", "claims"})
        self.assertEqual((res["schema"], res["command"], res["status"]),
                         ("quote-capture-result/2", "capture", "created"))
        self.assertEqual(res["request_sha256"], ws.sha)
        self.assertEqual(res["manifest_sha256"], sha(canon(manifest)))
        self.assertEqual(res["provenance_sha256"], sha(canon(prov)))
        self.assertEqual(res["prepared"]["submitted"], 2)
        self.assertEqual(res["parser_report"]["selected_rows"], 2)
        self.assertEqual(res["parser_report"]["market_reports"]["twse"]["source_text_sha256"],
                         sha(twse_text))
        self.assertFalse(any(res["claims"].values()))
        return prov

    def test_utf8_both_exact_contract(self):
        ws = self.ws()
        before = sorted(os.listdir(ws.dir))
        res = self.ok(ws)
        self.assertEqual([c.host for c in self.net.conns], [TWSE_HOST, TPEX_HOST])
        self.assertTrue(all(c[1] == 30.0 for c in self.net.calls))
        headers = {"Accept": "text/csv", "Accept-Encoding": "identity",
                   "User-Agent": "stock-research-quote-capture/2"}
        self.assertEqual(self.net.conns[0].requests, [(
            "GET", "/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date=20250102",
            headers)])
        self.assertEqual(self.net.conns[1].requests, [(
            "GET", "/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date=2025/01/02",
            headers)])
        # one 64 KiB-bounded read per data chunk plus the empty terminator
        for resp in self.net.responses.values():
            self.assertEqual(len(resp.reads), 2)
            self.assertTrue(all(n <= 64 * 1024 for n in resp.reads))
        self.check_bundle(ws, res, TWSE_UTF8, TPEX_UTF8, UTF8_TYPE, UTF8_TYPE,
                          ("utf-8", "utf-8"), ("utf-8", "utf-8"))
        out = self.out()
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode) & ~0o700, 0)
        for name in SEVEN_FILES:
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(out, name)).st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(ws.dir)), before)

    def test_ms950_both_matches_utf8_parse(self):
        ws1 = self.ws("in1")
        res_utf8 = self.ok(ws1, "o1")
        self.clock.mono = self.clock.mono0  # fresh timeline: timestamps start at ts(0) again
        self.net.serve((TWSE_CP950, MS950_TYPE), (TPEX_CP950, MS950_TYPE))
        self.assertNotEqual(TWSE_CP950, TWSE_UTF8)
        ws2 = self.ws("in2")
        res = self.ok(ws2, "o2")
        self.check_bundle(ws2, res, TWSE_CP950, TPEX_CP950, MS950_TYPE, MS950_TYPE,
                          ("ms950", "cp950"), ("ms950", "cp950"), out="o2")
        self.assertEqual(res["parser_report"], res_utf8["parser_report"])
        self.assertEqual(res["prepared"]["submitted"], res_utf8["prepared"]["submitted"])
        # wire hash differs from text hash for MS950 (no wire==text claim)
        prov = json.loads(self.read_out("provenance.json", "o2"))
        for record in prov["markets"].values():
            self.assertNotEqual(record["wire_sha256"], record["text_sha256"])

    def test_mixed_market_charsets(self):
        for i, (twse, tpex, tw_cs, tp_cs) in enumerate((
                ((TWSE_CP950, MS950_TYPE), (TPEX_UTF8, UTF8_TYPE),
                 ("ms950", "cp950"), ("utf-8", "utf-8")),
                ((TWSE_UTF8, UTF8_TYPE), (TPEX_CP950, MS950_TYPE),
                 ("utf-8", "utf-8"), ("ms950", "cp950")))):
            self.clock.mono = self.clock.mono0  # fresh timeline per run
            self.net.serve(twse, tpex)
            ws = self.ws("in%d" % i)
            res = self.ok(ws, "o%d" % i)
            self.check_bundle(ws, res, twse[0], tpex[0], twse[1], tpex[1], tw_cs, tp_cs,
                              out="o%d" % i)

    def test_header_aliases_and_missing_charset(self):
        cases = (
            ("text/csv", TWSE_UTF8, None, "utf-8", "text/csv"),
            ("TEXT/CSV; Charset=UTF-8", TWSE_UTF8, "utf-8", "utf-8", "text/csv"),
            ('application/csv; charset="utf8"', TWSE_UTF8, "utf-8", "utf-8", "application/csv"),
            ("text/plain", TWSE_UTF8, None, "utf-8", "text/plain"),
            ("application/octet-stream ; charset = utf-8", TWSE_UTF8, "utf-8", "utf-8",
             "application/octet-stream"),
            ("text/csv; charset=CP950", TWSE_CP950, "ms950", "cp950", "text/csv"),
            ('text/plain; charset="MS950"', TWSE_CP950, "ms950", "cp950", "text/plain"),
        )
        for i, (header, body, charset, codec, mime) in enumerate(cases):
            self.net.serve((body, header), (TPEX_UTF8, UTF8_TYPE))
            self.ok(self.ws("in%d" % i), "out%d" % i)
            rec = json.loads(self.read_out("provenance.json", "out%d" % i))["markets"]["twse"]
            self.assertEqual(rec["content_type_header"], header)  # exact original string
            self.assertEqual((rec["content_type"], rec["charset"], rec["codec"]),
                             (mime, charset, codec))
            self.assertEqual(self.read_out("twse.http.bin", "out%d" % i), body)
            self.assertEqual(self.read_out("twse.txt", "out%d" % i), TWSE_UTF8)

    def test_cp950_non_roundtrip_wire_is_kept(self):
        """a2cc and a451 both decode to the same character; the wire is never rewritten."""
        canonical = TWSE_TEXT.replace('"TSMC"', '"十"').encode("cp950")
        alternate = canonical.replace(b'"\xa4\x51"', b'"\xa2\xcc"')
        self.assertNotEqual(canonical, alternate)
        self.assertEqual(alternate.decode("cp950"), canonical.decode("cp950"))
        self.assertNotEqual(alternate.decode("cp950").encode("cp950"), alternate)
        self.net.serve((alternate, MS950_TYPE), (TPEX_UTF8, UTF8_TYPE))
        self.ok(self.ws(), "o1")
        self.assertEqual(self.read_out("twse.http.bin", "o1"), alternate)
        text = alternate.decode("cp950").encode("utf-8")
        self.assertEqual(self.read_out("twse.txt", "o1"), text)
        rec = json.loads(self.read_out("provenance.json", "o1"))["markets"]["twse"]
        self.assertEqual(rec["wire_sha256"], sha(alternate))
        self.assertEqual(rec["text_sha256"], sha(text))
        self.assertNotEqual(rec["wire_sha256"], sha(canonical))

    def test_normalize_preserves_bom_and_crlf(self):
        """BOM/CRLF are kept by the shared codec; checked on the adapter, not the parser."""
        codec = qc._load_wire_codec()
        bom = b"\xef\xbb\xbf" + TWSE_UTF8.replace(b"\n", b"\r\n")
        decoded = qc._normalize("twse", codec, bom, UTF8_TYPE)
        self.assertEqual(decoded.utf8, bom)  # BOM + CRLF unchanged (UTF-8 test only)
        cp = TPEX_TEXT.replace("\n", "\r\n").encode("cp950")
        decoded = qc._normalize("tpex", codec, cp, MS950_TYPE)
        self.assertEqual(decoded.utf8, TPEX_TEXT.replace("\n", "\r\n").encode("utf-8"))
        self.assertEqual(decoded.wire_sha256, sha(cp))
        # a CP950 ASCII-only name with U+FEFF cannot be encoded: not every UTF-8 fixture fits
        with self.assertRaises(UnicodeEncodeError):
            "﻿".encode("cp950")

    def test_chunked_and_no_length_bodies(self):
        pieces = [TWSE_UTF8[i:i + 100] for i in range(0, len(TWSE_UTF8), 100)]
        self.net.responses[TWSE_HOST] = Resp(
            self.clock, headers=[("Content-Type", "text/csv"),
                                 ("Transfer-Encoding", "chunked")], chunks=pieces)
        self.net.responses[TPEX_HOST] = Resp(
            self.clock, TPEX_UTF8, headers=[("Content-Type", "text/csv")])
        self.ok(self.ws())
        self.assertEqual(self.read_out("twse.http.bin"), TWSE_UTF8)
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
        real = REAL_NEW_CONNECTION(TWSE_HOST, 30.0)  # constructs only; no connect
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
                self.assertEqual(qc.CA_FILE, "/etc/ssl/certs/ca-certificates.crt")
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
        with mock.patch.object(qc, "_load_bundle", side_effect=AssertionError("loaded")), \
                mock.patch.object(qc, "_load_wire_codec", side_effect=AssertionError("loaded")):
            for argv in cases:
                self.expect_failure(argv, 2, "usage_error", "arguments")
        self.assertEqual(self.net.conns, [])
        self.assertFalse(os.path.lexists(self.out()))

    def test_help_is_network_and_pin_free(self):
        with mock.patch.object(qc, "_load_bundle", side_effect=AssertionError("loaded")), \
                mock.patch.object(qc, "_load_wire_codec", side_effect=AssertionError("loaded")):
            for argv in (["--help"], ["-h"], ["capture", "--help"]):
                code, out, err = run_main(argv)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("--allow-network", out)
                self.assertIn("quote_capture_v2.py", out)
        self.assertEqual(self.net.conns, [])

    def test_both_pins_load_before_first_http(self):
        events = []
        real_bundle, real_codec = qc._load_bundle, qc._load_wire_codec

        def bundle():
            events.append("bundle")
            return real_bundle()

        def codec():
            events.append("codec")
            return real_codec()

        def factory(host, timeout):
            events.append("http")
            return self.net.factory(host, timeout)

        with mock.patch.object(qc, "_load_bundle", bundle), \
                mock.patch.object(qc, "_load_wire_codec", codec), \
                mock.patch.object(qc, "_new_connection", factory):
            self.ok(self.ws())
        self.assertEqual(events, ["bundle", "codec", "http", "http"])

    def test_request_rejections(self):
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
            ws = self.ws("c%d" % i, mutate=fn)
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

    def variant(self, name, relpath):
        dst = os.path.join(self.tmp, name)
        os.mkdir(dst)
        for f in ("quote_capture_v2.py", "quote_bundle.py", "offline_ingest.py",
                  "wire_encoding.py"):
            shutil.copy(os.path.join(HERE, f), dst)
        shutil.copytree(os.path.join(HERE, "dependencies"), os.path.join(dst, "dependencies"))
        if relpath is not None:
            with open(os.path.join(dst, relpath), "ab") as fh:
                fh.write(b"\n# tampered\n")
        return dst

    def test_pin_tamper_detected_before_http(self):
        ws = self.ws()
        for name, rel in (("t1", "quote_bundle.py"), ("t2", "offline_ingest.py"),
                          ("t3", "dependencies/quotes.py"), ("t4", "wire_encoding.py")):
            with mock.patch.object(qc, "SCRIPT_DIR", self.variant(name, rel)):
                self.no_http_fail(ws, "dependency_hash_mismatch", stage="dependencies",
                                  name="o" + name)
        # an untampered copy still works (the copies are valid pin locations)
        with mock.patch.object(qc, "SCRIPT_DIR", self.variant("good", None)):
            self.ok(ws, "ogood")

    def test_missing_or_unsafe_pin_files_fail_before_http(self):
        ws = self.ws()
        empty = os.path.join(self.tmp, "empty")
        os.mkdir(empty)
        with mock.patch.object(qc, "SCRIPT_DIR", empty):
            self.no_http_fail(ws, "file_unreadable", stage="dependencies", name="o1")
        only_bundle = os.path.join(self.tmp, "only-bundle")
        os.mkdir(only_bundle)
        shutil.copy(os.path.join(HERE, "quote_bundle.py"), only_bundle)
        with mock.patch.object(qc, "SCRIPT_DIR", only_bundle):  # wire codec missing
            self.no_http_fail(ws, "file_unreadable", stage="dependencies", name="o2")
        linked = self.variant("linked", None)
        os.remove(os.path.join(linked, "wire_encoding.py"))
        os.symlink(os.path.join(HERE, "wire_encoding.py"), os.path.join(linked, "wire_encoding.py"))
        with mock.patch.object(qc, "SCRIPT_DIR", linked):  # symlink refused
            self.no_http_fail(ws, "file_unreadable", stage="dependencies", name="o3")
        big = self.variant("big", None)
        with open(os.path.join(big, "wire_encoding.py"), "wb") as fh:
            fh.write(b"#" * (256 * 1024 + 1))
        with mock.patch.object(qc, "SCRIPT_DIR", big):
            self.no_http_fail(ws, "file_too_large", stage="dependencies", name="o4")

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
# HTTP reader contract and wire normalization (synthetic responses)
# --------------------------------------------------------------------------


class HttpContractTests(Base):
    def body_resp(self, headers, body=TWSE_UTF8, **kw):
        return Resp(self.clock, body, headers, **kw)

    def test_statuses(self):
        for i, status in enumerate((301, 302, 307, 204, 404, 429, 500, "200", True)):
            self.twse_fail(self.body_resp([("Content-Type", "text/csv"),
                                           ("Location", "https://x/")], status=status),
                           "status_rejected", name="o%d" % i)

    def test_header_rejections(self):
        ct = ("Content-Type", "text/csv")
        cases = [
            ([], "content_type_rejected"),  # missing header: no null fallback
            ([("Content-Type", "text/html; charset=utf-8")], "content_type_rejected"),
            ([("Content-Type", "application/json")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=big5")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=950")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=utf-8; x=1")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=utf-8; charset=ms950")],
             "content_type_rejected"),
            ([("Content-Type", "text/csv; boundary=x")], "content_type_rejected"),
            ([("Content-Type", "text/csv;")], "content_type_rejected"),
            ([("Content-Type", "")], "content_type_rejected"),
            ([("Content-Type", "text/csv\x00")], "content_type_rejected"),
            ([("Content-Type", "text/csv\r\nX: y")], "content_type_rejected"),
            ([("Content-Type", "text/csv\x7f")], "content_type_rejected"),
            ([("Content-Type", "text/csv\x01")], "content_type_rejected"),
            ([("Content-Type", "text/csv; charset=utf-8é")], "content_type_rejected"),
            ([("Content-Type", "text/csv" + " " * 249)], "content_type_rejected"),  # 257 chars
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
        self.twse_fail(endless, "body_too_large", "e8")  # wire size failure stays exit 5
        self.assertLessEqual(max(endless.reads), 64 * 1024)
        self.assertLessEqual(len(endless.reads), 8 * 1024 * 1024 // 65536 + 1)
        self.twse_fail(self.body_resp([ct], None, chunks=[bytearray(b"abc")]),
                       "transport_failed", "e9")

    def test_invalid_wire_bytes_fail_without_output_or_fallback(self):
        self.decode_fail(twse=(b"\xff\xfe\x00bad", UTF8_TYPE), name="o1")
        self.decode_fail(tpex=(b"\xff\xfe\x00bad", "text/csv"), name="o2")  # default = UTF-8
        self.decode_fail(twse=(b"\xff\xff", MS950_TYPE), name="o3")
        # valid UTF-8 declared MS950 is strictly rejected and NOT repaired as UTF-8
        valid_utf8_invalid_cp950 = b'"x"\xe2\x80\x80\n'
        self.assertEqual(valid_utf8_invalid_cp950.decode("utf-8"), '"x" \n')
        with self.assertRaises(UnicodeDecodeError):
            valid_utf8_invalid_cp950.decode("cp950")
        self.decode_fail(twse=(valid_utf8_invalid_cp950, MS950_TYPE), name="o4")
        # valid CP950 bytes declared UTF-8 are rejected, not guessed as MS950
        self.decode_fail(twse=(TWSE_CP950, UTF8_TYPE), name="o5")

    def test_utf8_expansion_overflow_creates_no_output(self):
        # 2 bytes of CP950 become 3 bytes of UTF-8: wire fits in 8 MiB, UTF-8 does not
        wire = b"\xa4\x51" * 2_900_000
        self.assertLessEqual(len(wire), 8 * 1024 * 1024)
        self.decode_fail(twse=(wire, MS950_TYPE), code="utf8_too_large", name="o1")

    def test_codec_failure_mapping_is_a_fixed_allowlist(self):
        codec = qc._load_wire_codec()

        def raising(stage, code):
            def fn(_wire, _header):
                raise codec.WireEncodingError(stage, code)
            return mock.patch.object(codec, "normalize_body", fn)

        table = (("body", "decode_failed", "decode", "decode_failed", 2),
                 ("body", "utf8_too_large", "decode", "utf8_too_large", 2),
                 ("body", "wire_too_large", "twse", "body_too_large", 5),
                 ("body", "body_empty", "twse", "body_empty", 5),
                 ("header", "charset_rejected", "twse", "content_type_rejected", 5),
                 ("body", "body_type_invalid", "decode", "unexpected_result", 4),
                 ("body", SENTINEL, "decode", "unexpected_result", 4))
        for stage, code, want_stage, want_code, want_exit in table:
            with raising(stage, code):
                with self.assertRaises(qc.CaptureFailure) as cm:
                    qc._normalize("twse", codec, TWSE_UTF8, UTF8_TYPE)
            self.assertEqual((cm.exception.stage, cm.exception.code, cm.exception.exit_code),
                             (want_stage, want_code, want_exit))
            self.assertNotIn(SENTINEL, repr(cm.exception) + str(cm.exception))

    def test_normalize_called_once_per_market_after_both_received(self):
        order = []
        codec_holder = {}
        real_load = qc._load_wire_codec

        def load():
            codec = real_load()
            real = codec.normalize_body

            def spy(wire, header):
                order.append(("normalize", len(self.net.conns), header))
                return real(wire, header)
            codec.normalize_body = spy
            codec_holder["c"] = codec
            return codec

        with mock.patch.object(qc, "_load_wire_codec", load):
            self.net.serve((TWSE_CP950, MS950_TYPE), (TPEX_UTF8, UTF8_TYPE))
            self.ok(self.ws())
        self.assertEqual(order, [("normalize", 2, MS950_TYPE), ("normalize", 2, UTF8_TYPE)])

    def test_second_market_failure_creates_no_output(self):
        for i, resp in enumerate((Resp(self.clock, TPEX_UTF8, status=500),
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

    def parse_fail(self, ws, out):
        """Real pinned parser rejection (exact parse_* subcode is the parser's)."""
        rc, stdout, err = run_main(ws.argv(out))
        doc = json.loads(err)
        self.assertEqual((rc, stdout, doc["stage"], doc["command"]), (2, "", "parse", "capture"))
        self.assertTrue(doc["code"].startswith("parse_"), doc["code"])
        self.assertIs(doc["output_may_be_partial"], False)
        self.assertFalse(os.path.lexists(out))

    def test_actual_parser_date_mismatch_creates_no_output(self):
        def later(r):
            r["event"]["source_date"] = "2025-01-03"
        self.parse_fail(self.ws(mutate=later), self.out())
        self.assertEqual(len(self.net.conns), 2)

    def test_html_body_fails_in_parser_before_mkdir(self):
        html = b"<html><body>maintenance</body></html>"
        self.net.serve((html, UTF8_TYPE), (TPEX_UTF8, UTF8_TYPE))
        self.parse_fail(self.ws(), self.out())
        self.net.serve((TWSE_CP950, MS950_TYPE), (html, MS950_TYPE))
        self.parse_fail(self.ws("in2"), self.out("o2"))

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
        resp = Resp(self.clock, TWSE_UTF8)
        self.twse_fail(resp, "budget_exceeded", "o1")
        self.assertEqual(resp.reads, [])
        self.net.request_cost = 0.25
        self.twse_fail(Resp(self.clock, TWSE_UTF8, read_cost=61.0), "budget_exceeded", "o2")
        self.net.response_cost = 59.9 - 0.25  # per-market budget is soft: just inside is accepted
        self.net.responses[TWSE_HOST] = Resp(self.clock, TWSE_UTF8, read_cost=0.0)
        self.net.responses[TPEX_HOST] = Resp(self.clock, TPEX_UTF8, read_cost=0.0)
        self.ok(self.ws(), "o3")

    def test_monotonic_going_backwards_is_rejected(self):
        step = lambda: setattr(self.clock, "mono", self.clock.mono - 5_000_000_000)
        self.twse_fail(Resp(self.clock, TWSE_UTF8, on_read=step), "clock_invalid", "o1")

    def test_wall_clock_backwards_within_and_between_markets(self):
        back = lambda: setattr(self.clock, "skew", datetime.timedelta(seconds=-10))
        self.twse_fail(Resp(self.clock, TWSE_UTF8, on_read=back), "clock_backward", "o1")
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

    def test_observation_time_is_tpex_local_completion_not_server_or_requested_date(self):
        self.net.responses[TWSE_HOST] = Resp(self.clock, TWSE_UTF8, [
            ("Content-Type", UTF8_TYPE), ("Content-Length", str(len(TWSE_UTF8))),
            ("Date", "Thu, 02 Jan 2025 08:00:00 GMT")])
        self.ok(self.ws())
        manifest = json.loads(self.read_out("manifest.json"))
        self.assertEqual(manifest["event"]["observed_at"], ts(2.4))
        self.assertNotIn("2025", manifest["event"]["observed_at"])
        prov = json.loads(self.read_out("provenance.json"))
        self.assertEqual(prov["markets"]["tpex"]["completed_at"], ts(2.4))
        self.assertLessEqual(prov["markets"]["twse"]["completed_at"],
                             prov["markets"]["tpex"]["started_at"])


# --------------------------------------------------------------------------
# Publication / output failure semantics (the pinned publisher is reused as-is)
# --------------------------------------------------------------------------


class PublicationTests(Base):
    def test_race_on_reservation_is_rejected_without_touching_target(self):
        self.net.on_close[TPEX_HOST] = lambda: os.mkdir(self.out())  # appears after HTTP
        self.expect_failure(self.ws().argv(self.out()), 3, "output_exists", "output",
                            partial=False)
        self.assertEqual(os.listdir(self.out()), [])

    def test_concurrent_reservation_owner_keeps_its_directory(self):
        marker = []

        def reserve_with_content():
            os.mkdir(self.out())
            with open(os.path.join(self.out(), "theirs.txt"), "wb") as fh:
                fh.write(b"theirs")
            marker.append(True)

        self.net.on_close[TPEX_HOST] = reserve_with_content
        self.expect_failure(self.ws().argv(self.out()), 3, "output_exists", "output")
        self.assertEqual(marker, [True])
        self.assertEqual(os.listdir(self.out()), ["theirs.txt"])
        self.assertEqual(self.read_out("theirs.txt"), b"theirs")

    def test_publish_failure_leaves_partial_true_and_nothing_deleted(self):
        with mock.patch("os.link", side_effect=OSError("injected")):
            self.expect_failure(self.ws().argv(self.out()), 3, "output_failed", "output",
                                partial=True)
        names = sorted(os.listdir(self.out()))
        self.assertNotIn("manifest.json", names)
        self.assertIn(".manifest.pending", names)
        for name in ("universe.json", "twse.http.bin", "tpex.http.bin", "twse.txt",
                     "tpex.txt", "provenance.json"):
            self.assertIn(name, names)
        self.assertEqual(self.read_out("twse.http.bin"), TWSE_UTF8)

    def test_write_failure_midway_is_partial_and_not_cleaned(self):
        real_write = os.write
        calls = []

        def flaky(fd, data):
            calls.append(1)
            if len(calls) == 3:
                raise OSError("injected")
            return real_write(fd, data)

        with mock.patch("os.write", flaky):
            self.expect_failure(self.ws().argv(self.out()), 3, "output_failed", "output",
                                partial=True)
        self.assertTrue(os.path.isdir(self.out()))
        self.assertNotIn("manifest.json", os.listdir(self.out()))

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
        self.assertEqual((doc["schema"], doc["code"], doc["stage"], doc["output_may_be_partial"]),
                         ("quote-capture-error/2", "output_failed", "output", True))
        self.assertEqual(sorted(os.listdir(self.out())), SEVEN_FILES)

    def test_no_secret_or_response_echo_in_errors(self):
        self.net.responses[TWSE_HOST] = Resp(
            self.clock, SENTINEL.encode(), [("Content-Type", "text/html"),
                                            ("X-Secret", SENTINEL)], status=500)
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": SENTINEL, "POSTGRES_PASSWORD": SENTINEL}):
            self.expect_failure(self.ws().argv(self.out(SENTINEL)), 5, "status_rejected", "twse")
        self.assertFalse(os.path.lexists(self.out(SENTINEL)))

    def test_decode_and_header_errors_do_not_echo_header_or_body(self):
        secret_header = "text/csv; charset=" + SENTINEL
        self.net.responses[TWSE_HOST] = Resp(self.clock, SENTINEL.encode(), [
            ("Content-Type", secret_header), ("Content-Length", str(len(SENTINEL)))])
        self.expect_failure(self.ws().argv(self.out("o1")), 5, "content_type_rejected", "twse")
        self.net.serve((b"\xff" + SENTINEL.encode(), UTF8_TYPE), (TPEX_UTF8, UTF8_TYPE))
        self.expect_failure(self.ws("in2").argv(self.out("o2")), 2, "decode_failed", "decode")


if __name__ == "__main__":
    unittest.main()
