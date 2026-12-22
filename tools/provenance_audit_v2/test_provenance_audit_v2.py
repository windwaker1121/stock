"""Tests for provenance_audit_v2.py (author-written; NOT executed by the author).

The real pinned bundle/entry/parser/dependencies and the real pinned wire codec are
used for every data check.  Patches only observe reads/ordering, prove that the
environment/network/filesystem-writes are unused, or inject failures; each such
test says so.  No subprocess, network or database.

All timestamps below are SIMULATED values (SIMULATED_*), used only to exercise
format and ordering rules; they are not real exchange captures.

``unittest.TestCase.fail`` is inherited and never overridden.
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

import provenance_audit_v2 as pa

HERE = os.path.dirname(os.path.realpath(__file__))

CAPTURE = "http-capture"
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
# One CJK character with two valid CP950 byte spellings: a451 (canonical) and a2cc.
TWSE_TEXT_SHI = TWSE_TEXT.replace('"TSMC"', '"十"')

UNIVERSE_RAW = b'[ "2330",\r\n  "6488" ]\r\n'
EVENT_ID = "11111111-1111-4111-8111-111111111111"
REQUEST_SHA = "ab" * 32  # format only; the request bytes are never available

SIMULATED_TWSE_START = "2026-01-01T00:00:00.000000Z"
SIMULATED_TWSE_DONE = "2026-01-01T00:00:01.000000Z"
SIMULATED_TPEX_START = "2026-01-01T00:00:02.000000Z"
SIMULATED_TPEX_DONE = "2026-01-01T00:00:03.000000Z"

CLAIM_KEYS = ("historical_availability_verified", "source_authenticity_verified",
              "production_deployed")
TOP_KEYS = ("schema", "mode", "observation_basis", "request_sha256", "manifest_sha256",
            "original_published_at", "markets", "claims")
RECORD_KEYS = ("profile", "url", "started_at", "completed_at", "elapsed_ns", "status",
               "content_type_header", "content_type", "charset", "codec", "wire_path",
               "wire_sha256", "wire_bytes", "text_path", "text_sha256", "text_bytes")
DATA_FILES = ("universe.json", "twse.http.bin", "tpex.http.bin", "twse.txt", "tpex.txt")
DEP_FILES = ("archive.py", "quotes.py", "ingestion.py", "receipts.py")
PINNED = ("quote_bundle.py", "offline_ingest.py", "wire_encoding.py")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canon(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=True, indent=2,
                       allow_nan=False) + "\n").encode("ascii")


def read_bytes(path):
    return pathlib.Path(path).read_bytes()


def snapshot(root):
    """Names, bytes, mode and mtime of everything below root."""
    result = {}
    for base, dirs, files in os.walk(root):
        for name in sorted(dirs + files):
            path = os.path.join(base, name)
            info = os.lstat(path)
            data = read_bytes(path) if stat.S_ISREG(info.st_mode) else None
            result[os.path.relpath(path, root)] = (info.st_mode, info.st_mtime_ns, data)
    return result


Spec = collections.namedtuple("Spec", "header wire text mime charset codec")


def make_spec(kind, text):
    """Independent description of one market's wire/text pair (not derived by the code)."""
    if isinstance(kind, Spec):
        return kind
    utf8 = text.encode("utf-8")
    if kind == "utf8":
        return Spec("text/csv; charset=utf-8", utf8, utf8, "text/csv", "utf-8", "utf-8")
    if kind == "noparam":  # missing charset defaults to UTF-8; charset field is null
        return Spec("text/csv", utf8, utf8, "text/csv", None, "utf-8")
    if kind == "alias":  # alias spelling, upper case, quoted, canonical record values
        return Spec('Text/CSV ; CharSet = "UTF8"', utf8, utf8, "text/csv", "utf-8", "utf-8")
    if kind == "ms950":
        return Spec("text/csv; charset=ms950", text.encode("cp950"), utf8,
                    "text/csv", "ms950", "cp950")
    if kind == "cp950alias":
        return Spec("application/csv; charset=CP950", text.encode("cp950"), utf8,
                    "application/csv", "ms950", "cp950")
    if kind == "bom":  # BOM is neither stripped from wire nor from text
        return Spec("text/csv; charset=utf-8", BOM + utf8, BOM + utf8,
                    "text/csv", "utf-8", "utf-8")
    raise AssertionError(kind)


class Workspace:
    """One seven-file bundle directory built independently of the code under test."""

    def __init__(self, root, name="w", twse="utf8", tpex="utf8", source_date="2025-01-02",
                 twse_text=TWSE_TEXT, tpex_text=TPEX_TEXT):
        self.dir = os.path.join(root, name)
        os.mkdir(self.dir)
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

    def write(self, mutate_prov=None, mutate_manifest=None, prov_bytes=None,
              manifest_bytes=None):
        manifest = self.base_manifest()
        if mutate_manifest is not None:
            mutate_manifest(manifest)
        self.manifest_bytes = canon(manifest) if manifest_bytes is None else manifest_bytes
        self.manifest_sha = sha(self.manifest_bytes)
        prov = self.base_provenance(self.manifest_sha)
        if mutate_prov is not None:
            mutate_prov(prov)
        self.prov = prov
        self.prov_bytes = canon(prov) if prov_bytes is None else prov_bytes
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

    def audit(self, mode=CAPTURE, manifest_sha=None, prov_sha=None):
        return pa.audit_bundle(
            self.manifest_path,
            self.manifest_sha if manifest_sha is None else manifest_sha,
            self.prov_sha if prov_sha is None else prov_sha,
            mode,
        )

    def verify(self):
        return pa.verify_bundle(self.manifest_path, self.manifest_sha, self.prov_sha, CAPTURE)

    def cli(self, mode=CAPTURE):
        return ["audit", "--manifest", self.manifest_path,
                "--expected-manifest-sha256", self.manifest_sha,
                "--expected-provenance-sha256", self.prov_sha,
                "--require-mode", mode]


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = pa.main(argv)
    return code, out.getvalue(), err.getvalue()


class Probe:
    """Observation hooks around the real pinned modules (behaviour is unchanged)."""

    def __init__(self):
        self.events = []
        self.real_bundle = pa._load_bundle
        self.real_wire = pa._load_wire_codec

    def bundle_loader(self):
        bundle = self.real_bundle()
        orig_load_entry = bundle.load_entry

        def load_entry():
            entry = orig_load_entry()
            self.events.append("entry")
            orig_deps = entry.load_pinned_dependencies
            orig_read = entry.read_bounded_file
            orig_json = entry.strict_json_loads
            orig_prep = entry.prepare_inputs

            def deps(*a, **k):
                self.events.append("deps")
                return orig_deps(*a, **k)

            def read(path, limit, stage):
                self.events.append("read:" + os.path.basename(path))
                return orig_read(path, limit, stage)

            def js(raw, stage):
                self.events.append("json")
                return orig_json(raw, stage)

            def prep(*a, **k):
                self.events.append("prepare")
                return orig_prep(*a, **k)

            entry.load_pinned_dependencies = deps
            entry.read_bounded_file = read
            entry.strict_json_loads = js
            entry.prepare_inputs = prep
            return entry

        bundle.load_entry = load_entry
        return bundle

    def wire_loader(self):
        codec = self.real_wire()
        self.events.append("wire")
        orig = codec.normalize_body

        def normalize(wire, header):
            self.events.append("normalize")
            return orig(wire, header)

        codec.normalize_body = normalize
        return codec

    @contextlib.contextmanager
    def patch(self):
        with mock.patch.object(pa, "_load_bundle", self.bundle_loader), \
                mock.patch.object(pa, "_load_wire_codec", self.wire_loader):
            yield self


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pav2-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.count = 0

    def ws(self, **kw):
        self.count += 1
        return Workspace(self.tmp, "w%d" % self.count, **kw)

    def outcome(self, ws, **kw):
        """(stage, code, exit_code) of the fixed-label failure the audit raises."""
        try:
            ws.audit(**kw)
        except Exception as exc:  # noqa: BLE001 - labels are asserted by the caller
            return (getattr(exc, "stage", None), getattr(exc, "code", None),
                    getattr(exc, "exit_code", None))
        self.fail("audit unexpectedly succeeded")

    def expect(self, ws, stage, code, exit_code=2, **kw):
        self.assertEqual(self.outcome(ws, **kw), (stage, code, exit_code))

    def cli_fail(self, argv, exit_code, stage, code):
        rc, out, err = run_main(argv)
        self.assertEqual(rc, exit_code)
        self.assertEqual(out, "")
        self.assertEqual(err.count("\n"), 1)
        doc = json.loads(err)
        self.assertEqual(set(doc), {"schema", "command", "status", "stage", "code"})
        self.assertEqual(doc["schema"], "quote-provenance-audit-error/2")
        self.assertEqual(doc["status"], "error")
        self.assertEqual((doc["stage"], doc["code"]), (stage, code))
        return doc, err

    def run_cases(self, cases, **ws_kw):
        for label, (mutation, stage, code) in cases.items():
            with self.subTest(label):
                ws = self.ws(**ws_kw).write(mutate_prov=mutation)
                self.expect(ws, stage, code)


def drop(*path):
    def f(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]
    return f


def put(*path_and_value):
    *path, value = path_and_value

    def f(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return f


class TestHelperSanity(Base):
    def test_fail_is_not_overridden(self):
        self.assertIs(Base.fail, unittest.TestCase.fail)
        self.assertIs(type(self).fail, unittest.TestCase.fail)

    def test_fixtures_are_what_the_tests_assume(self):
        self.assertEqual(TWSE_TEXT_SHI.count("十"), 1)
        self.assertEqual(TWSE_TEXT_SHI.encode("cp950").count(b"\xa4\x51"), 1)
        self.assertEqual(TWSE_TEXT.encode("cp950").decode("cp950"), TWSE_TEXT)
        self.assertEqual(TPEX_TEXT.encode("cp950").decode("cp950"), TPEX_TEXT)


class ValidTests(Base):
    EXPECTED_KEYS = {
        "schema", "command", "status", "mode", "observation_basis", "manifest_sha256",
        "provenance_sha256", "request_sha256", "request_bytes_verified",
        "provenance_consistency_verified", "wire_text_binding_verified",
        "database_write_enforced", "prepared", "parser_report", "claims",
    }

    def check_result(self, ws, res):
        self.assertEqual(set(res), self.EXPECTED_KEYS)
        self.assertEqual(res["schema"], "quote-provenance-audit/2")
        self.assertEqual((res["command"], res["status"]), ("audit", "verified"))
        self.assertEqual(res["mode"], CAPTURE)
        self.assertEqual(res["observation_basis"], "local-receive-clock")
        self.assertEqual(res["manifest_sha256"], sha(read_bytes(ws.manifest_path)))
        self.assertEqual(res["provenance_sha256"], sha(read_bytes(ws.path("provenance.json"))))
        self.assertEqual(res["request_sha256"], REQUEST_SHA)
        self.assertIs(res["request_bytes_verified"], False)
        self.assertIs(res["provenance_consistency_verified"], True)
        self.assertIs(res["wire_text_binding_verified"], True)
        self.assertIs(res["database_write_enforced"], False)
        self.assertEqual(res["claims"], {k: False for k in CLAIM_KEYS})
        for key in CLAIM_KEYS:
            self.assertIs(res["claims"][key], False)

    def test_codec_combinations_agree_with_real_parser(self):
        # Encodings that normalize to the SAME UTF-8 bytes give identical results.
        results = []
        for a, b in (("utf8", "utf8"), ("ms950", "ms950"), ("utf8", "ms950"),
                     ("ms950", "utf8"), ("noparam", "alias"), ("cp950alias", "utf8")):
            with self.subTest((a, b)):
                ws = self.ws(twse=a, tpex=b).write()
                res = ws.audit()
                self.check_result(ws, res)
                results.append(res)
        self.assertEqual(results[0]["prepared"]["submitted"], 2)
        self.assertEqual(results[0]["parser_report"]["selected_rows"], 2)
        for res in results[1:]:
            self.assertEqual(res["prepared"], results[0]["prepared"])
            self.assertEqual(res["parser_report"], results[0]["parser_report"])

    def test_bom_is_preserved_so_receipt_differs_but_parsed_rows_are_equal(self):
        base_ws = self.ws(twse="utf8", tpex="utf8").write()
        base = base_ws.verify()
        bom_ws = self.ws(twse="cp950alias", tpex="bom").write()
        self.assertEqual(bom_ws.specs["tpex"].text, BOM + base_ws.specs["tpex"].text)
        self.assertNotEqual(sha(bom_ws.specs["tpex"].text), sha(base_ws.specs["tpex"].text))
        bom = bom_ws.verify()
        self.check_result(bom_ws, bom.result)
        # Receipt metadata/payload change because the BOM bytes are retained and hashed.
        self.assertNotEqual(bom.result["prepared"], base.result["prepared"])
        self.assertNotEqual(bom.result["prepared"]["payload_sha256"],
                            base.result["prepared"]["payload_sha256"])
        # The parser still reads identical numeric rows and counts.
        self.assertEqual(bom.prepared.rows, base.prepared.rows)
        self.assertEqual(bom.result["prepared"]["submitted"],
                         base.result["prepared"]["submitted"])
        self.assertEqual(bom.result["parser_report"]["selected_rows"],
                         base.result["parser_report"]["selected_rows"])

    def test_ms950_wire_and_text_hashes_differ_but_both_are_bound(self):
        ws = self.ws(twse="ms950", tpex="ms950").write()
        for m in ("twse", "tpex"):
            self.assertNotEqual(sha(ws.specs[m].wire), sha(ws.specs[m].text))
        self.assertEqual(ws.audit()["status"], "verified")

    def test_cp950_duplicate_spellings_a451_and_a2cc_are_both_accepted(self):
        left, right = TWSE_TEXT_SHI.split("十")
        wire_a = left.encode("cp950") + b"\xa4\x51" + right.encode("cp950")
        wire_b = left.encode("cp950") + b"\xa2\xcc" + right.encode("cp950")
        self.assertEqual(wire_a.decode("cp950"), wire_b.decode("cp950"))
        self.assertNotEqual(wire_a, wire_b)
        utf8 = TWSE_TEXT_SHI.encode("utf-8")
        digests = []
        for wire in (wire_a, wire_b):
            spec = Spec("text/csv; charset=ms950", wire, utf8, "text/csv", "ms950", "cp950")
            ws = self.ws(twse=spec, twse_text=TWSE_TEXT_SHI).write()
            self.assertEqual(ws.audit()["status"], "verified")
            digests.append(ws.prov["markets"]["twse"]["wire_sha256"])
        self.assertNotEqual(digests[0], digests[1])

    def test_changed_raw_wire_with_same_utf8_requires_updated_record_hash(self):
        left, right = TWSE_TEXT_SHI.split("十")
        wire_a = left.encode("cp950") + b"\xa4\x51" + right.encode("cp950")
        wire_b = left.encode("cp950") + b"\xa2\xcc" + right.encode("cp950")
        spec = Spec("text/csv; charset=ms950", wire_a, TWSE_TEXT_SHI.encode(),
                    "text/csv", "ms950", "cp950")
        ws = self.ws(twse=spec, twse_text=TWSE_TEXT_SHI).write()
        with open(ws.path("twse.http.bin"), "wb") as fh:
            fh.write(wire_b)  # decodes to identical UTF-8, but the recorded hash is for wire_a
        self.expect(ws, "provenance", "provenance_mismatch")

    def test_request_hash_variant_is_valid_but_explicitly_unverified(self):
        for value in ("0" * 64, "f" * 64):
            ws = self.ws().write(mutate_prov=put("request_sha256", value))
            res = ws.audit()
            self.assertEqual(res["request_sha256"], value)
            self.assertIs(res["request_bytes_verified"], False)

    def test_wall_clock_and_elapsed_are_independent(self):
        def equal_times(p):
            for m in ("twse", "tpex"):
                p["markets"][m].update(started_at=SIMULATED_TWSE_START,
                                       completed_at=SIMULATED_TWSE_START)

        cases = {
            "all equal timestamps": (equal_times, True),
            "elapsed 0": (put("markets", "twse", "elapsed_ns", 0), False),
            "elapsed 60e9": (put("markets", "tpex", "elapsed_ns", 60_000_000_000), False),
            "elapsed 5 vs one second wall": (put("markets", "twse", "elapsed_ns", 5), False),
        }
        for label, (mut, shift) in cases.items():
            with self.subTest(label):
                ws = self.ws()
                if shift:
                    ws.observed_at = SIMULATED_TWSE_START
                ws.write(mutate_prov=mut)
                self.assertEqual(ws.audit()["status"], "verified")

    def test_all_four_mimes_and_charsets(self):
        for mime in ("text/csv", "application/csv", "text/plain", "application/octet-stream"):
            for charset in ("", "; charset=utf-8", "; charset=UTF8"):
                with self.subTest((mime, charset)):
                    header = mime + charset
                    spec = Spec(header, TWSE_TEXT.encode(), TWSE_TEXT.encode(), mime,
                                None if not charset else "utf-8", "utf-8")
                    self.assertEqual(self.ws(twse=spec).write().audit()["status"], "verified")

    def test_cli_success_one_json_line_and_option_order_free(self):
        ws = self.ws().write()
        argv = ws.cli()
        pairs = [argv[i:i + 2] for i in range(1, 9, 2)]
        reordered = ["audit"] + [x for pair in reversed(pairs) for x in pair]
        outputs = []
        for args in (argv, reordered):
            code, out, err = run_main(args)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(out.count("\n"), 1)
            self.assertTrue(out.isascii())
            outputs.append(json.loads(out))
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0]["status"], "verified")
        self.assertEqual(outputs[0], ws.audit())
        self.assertNotIn(self.tmp, out)

    def test_result_has_no_wire_bytes(self):
        ws = self.ws(twse="ms950").write()
        code, out, err = run_main(ws.cli())
        self.assertEqual(code, 0)
        self.assertNotIn(sha(ws.specs["twse"].wire) + "x", out)
        self.assertNotIn("wire_sha256", out)
        self.assertNotIn("content_type_header", out)


class ReadOrderTests(Base):
    def test_pins_load_first_and_each_file_is_read_exactly_once(self):
        for kinds in (("utf8", "utf8"), ("ms950", "bom")):
            with self.subTest(kinds):
                ws = self.ws(twse=kinds[0], tpex=kinds[1]).write()
                probe = Probe()
                with probe.patch():
                    ws.audit()
                events = probe.events
                reads = collections.Counter(e for e in events if e.startswith("read:"))
                dep_names = {"read:" + n for n in DEP_FILES}
                data_names = {"read:" + n for n in
                              ("manifest.json", "provenance.json") + DATA_FILES}
                # Any unexpected read fails here instead of being ignored.
                self.assertEqual(set(reads), dep_names | data_names)
                for name, n in reads.items():
                    self.assertEqual(n, 1, name)
                self.assertEqual(events[:3], ["wire", "entry", "deps"])
                first_data = min(events.index(n) for n in data_names)
                for name in dep_names:
                    self.assertLess(events.index(name), first_data)
                # Metadata: manifest then provenance, both before the first JSON decode.
                self.assertLess(events.index("read:manifest.json"),
                                events.index("read:provenance.json"))
                self.assertLess(events.index("read:provenance.json"), events.index("json"))
                data_order = [e for e in events if e in data_names]
                self.assertEqual(data_order, ["read:" + n for n in
                                              ("manifest.json", "provenance.json")
                                              + DATA_FILES])
                # Both normalizations happen once each, after every read, before prepare.
                self.assertEqual(events.count("normalize"), 2)
                last_read = max(i for i, e in enumerate(events) if e.startswith("read:"))
                first_norm = events.index("normalize")
                self.assertLess(last_read, first_norm)
                self.assertEqual(events.count("prepare"), 1)
                self.assertEqual(events[-1], "prepare")
                self.assertGreater(events.index("prepare"),
                                   max(i for i, e in enumerate(events) if e == "normalize"))

    def test_raw_hash_failures_precede_decode_normalize_and_parser(self):
        def corrupt(name):
            def f(ws):
                with open(ws.path(name), "ab") as fh:
                    fh.write(b" ")
            return f

        cases = (
            ("universe.json", ("universe", "hash_mismatch")),
            ("twse.txt", ("twse", "hash_mismatch")),
            ("tpex.txt", ("tpex", "hash_mismatch")),
            ("twse.http.bin", ("provenance", "provenance_mismatch")),
            ("tpex.http.bin", ("provenance", "provenance_mismatch")),
        )
        for name, (stage, code) in cases:
            with self.subTest(name):
                ws = self.ws().write()
                corrupt(name)(ws)
                probe = Probe()
                with probe.patch():
                    self.expect(ws, stage, code)
                self.assertNotIn("normalize", probe.events)
                self.assertNotIn("prepare", probe.events)

    def test_universe_is_parsed_from_the_single_read(self):
        ws = self.ws().write()
        probe = Probe()
        with probe.patch():
            vb = ws.verify()
        self.assertEqual(probe.events.count("read:universe.json"), 1)
        self.assertEqual(vb.inputs.universe, ("2330", "6488"))

    def test_malformed_provenance_never_reaches_parser_or_codec(self):
        for mutation in (drop("claims"), put("claims", "production_deployed", True),
                         put("markets", "twse", "status", 404),
                         put("markets", "tpex", "wire_bytes", True),
                         put("markets", "twse", "content_type_header", "text/html"),
                         put("manifest_sha256", "0" * 64)):
            ws = self.ws().write(mutate_prov=mutation)
            probe = Probe()
            with probe.patch():
                self.assertEqual(self.outcome(ws)[0], "provenance")
            self.assertNotIn("prepare", probe.events)
            self.assertNotIn("normalize", probe.events)

    def test_codec_text_failures_never_reach_parser(self):
        bad_text = Spec("text/csv; charset=utf-8", TWSE_TEXT.encode(), b"other\n", "text/csv",
                        "utf-8", "utf-8")
        ws = self.ws(twse=bad_text).write()
        probe = Probe()
        with probe.patch():
            self.expect(ws, "decode", "wire_text_mismatch")
        self.assertNotIn("prepare", probe.events)


class VerifyBundleTests(Base):
    def test_fields_and_result_equal_audit(self):
        ws = self.ws().write()
        vb = ws.verify()
        self.assertIsInstance(vb, pa.VerifiedBundle)
        self.assertEqual(vb._fields, ("result", "entry", "dependencies", "inputs", "prepared"))
        self.assertEqual(vb.result, ws.audit())
        self.assertIs(vb.result["prepared"], vb.prepared.prepared)
        self.assertIs(vb.result["parser_report"], vb.prepared.report)
        self.assertEqual(vb.inputs.manifest_sha256, ws.manifest_sha)
        with self.assertRaises(AttributeError):
            vb.result = {}  # namedtuple fields are immutable

    def test_inputs_hold_exact_retained_utf8_text(self):
        ws = self.ws(twse="ms950", tpex="bom").write()
        vb = ws.verify()
        for m in ("twse", "tpex"):
            item = vb.inputs.markets[m]
            self.assertEqual(item.name, m)
            self.assertEqual(item.encoding, "utf8")
            self.assertIs(type(item.data), bytes)
            self.assertEqual(item.data, ws.specs[m].text)
            self.assertEqual(item.text_sha256, sha(ws.specs[m].text))

    def test_retained_event_and_rows_survive_disk_changes_and_recompute(self):
        ws = self.ws(twse="ms950").write()
        vb = ws.verify()
        expected = vb.result["prepared"]["payload_sha256"]
        event_before = copy.deepcopy(vb.prepared.event)
        rows_before = copy.deepcopy(vb.prepared.rows)
        for name in ("twse.txt", "universe.json", "twse.http.bin"):
            with open(ws.path(name), "wb") as fh:
                fh.write(b"replaced")
        os.remove(ws.path("tpex.txt"))
        os.remove(ws.path("provenance.json"))

        def no_read(*a, **k):
            raise AssertionError("filesystem read after verification")

        with mock.patch.object(vb.entry, "read_bounded_file", no_read), \
                mock.patch.object(os, "open", no_read):
            described = vb.dependencies.receipts.prepare_event(
                vb.prepared.event, vb.prepared.rows)
        self.assertEqual(described["payload_sha256"], expected)
        self.assertEqual(described["submitted"], vb.result["prepared"]["submitted"])
        self.assertEqual(vb.prepared.event, event_before)
        self.assertEqual(vb.prepared.rows, rows_before)
        # Scope: retained verified bytes only; not DB enforcement, and nested data are
        # plain mutable objects (trusted in-process API, not a capability).

    def test_bad_provenance_returns_no_verified_bundle(self):
        ws = self.ws().write(mutate_prov=put("claims", "production_deployed", True))
        result = None
        with self.assertRaises(pa.AuditFailure) as cm:
            result = ws.verify()
        self.assertIsNone(result)
        self.assertEqual((cm.exception.stage, cm.exception.code),
                         ("provenance", "schema_invalid"))

    def test_audit_bundle_delegates_with_same_context(self):
        ws = self.ws().write()
        ctx = pa._Ctx()
        sentinel = pa.VerifiedBundle({"x": 1}, None, None, None, None)
        with mock.patch.object(pa, "verify_bundle", return_value=sentinel) as m:
            out = pa.audit_bundle(ws.manifest_path, ws.manifest_sha, ws.prov_sha, CAPTURE, ctx)
        self.assertIs(out, sentinel.result)
        self.assertIs(m.call_args[0][4], ctx)

    def test_caller_context_command_is_preserved_and_fields_filled(self):
        ws = self.ws().write()
        ctx = types.SimpleNamespace(command="future-wrapper", stage=None, bundle=None,
                                    entry=None, codec=None)
        vb = pa.verify_bundle(ws.manifest_path, ws.manifest_sha, ws.prov_sha, CAPTURE, ctx)
        self.assertEqual(ctx.command, "future-wrapper")
        self.assertIs(ctx.entry, vb.entry)
        self.assertIsNotNone(ctx.bundle)
        self.assertIsNotNone(ctx.codec)
        self.assertIn(ctx.stage, pa.STAGES)

    def test_default_context_is_fresh_per_call(self):
        ws = self.ws().write()
        first = ws.verify()
        second = ws.verify()
        self.assertIsNot(first.entry, second.entry)
        self.assertIsNot(first.dependencies, second.dependencies)

    def test_api_propagates_keyboard_interrupt_but_cli_redacts_it(self):
        ws = self.ws().write()
        with mock.patch.object(pa, "_load_bundle", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ws.audit()
            self.cli_fail(ws.cli(), 130, "dependencies", "interrupted")


class NoSideEffectTests(Base):
    def test_no_filesystem_writes_and_tree_unchanged(self):
        write_flags = (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        real_open = os.open

        def guarded_open(path, flags, *a, **k):
            if flags & write_flags:
                raise AssertionError("write-capable open")
            return real_open(path, flags, *a, **k)

        def forbidden(*a, **k):
            raise AssertionError("filesystem mutation")

        ws = self.ws(twse="ms950").write()
        before = snapshot(self.tmp)
        with mock.patch.object(os, "open", guarded_open), \
                mock.patch.object(os, "mkdir", forbidden), \
                mock.patch.object(os, "unlink", forbidden), \
                mock.patch.object(os, "remove", forbidden), \
                mock.patch.object(os, "rename", forbidden), \
                mock.patch.object(os, "replace", forbidden), \
                mock.patch.object(os, "link", forbidden), \
                mock.patch.object(os, "symlink", forbidden):
            self.assertEqual(ws.audit()["status"], "verified")
            code, out, err = run_main(ws.cli())
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(snapshot(self.tmp), before)

    def test_failure_paths_leave_tree_unchanged(self):
        ws = self.ws().write(mutate_prov=put("markets", "twse", "status", 404))
        before = snapshot(self.tmp)
        self.expect(ws, "provenance", "provenance_mismatch")
        self.assertEqual(snapshot(self.tmp), before)

    def test_environment_and_network_are_unused(self):
        env = {k: "SENTINEL" for k in (
            "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER",
            "POSTGRES_PASSWORD", "PGHOST", "PGPASSWORD", "DATABASE_URL",
            "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY")}

        def no_network(*a, **k):
            raise AssertionError("network used")

        ws = self.ws().write()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(socket.socket, "connect", no_network), \
                mock.patch.object(socket, "create_connection", no_network), \
                mock.patch.object(socket, "getaddrinfo", no_network):
            self.assertEqual(ws.audit()["status"], "verified")
            for key, value in env.items():
                self.assertEqual(os.environ[key], value)  # neither scrubbed nor consumed

    def test_help_loads_nothing_and_does_no_io(self):
        def no_io(*a, **k):
            raise AssertionError("io")

        with mock.patch.object(pa, "_load_bundle", side_effect=AssertionError("load")), \
                mock.patch.object(pa, "_load_wire_codec", side_effect=AssertionError("load")), \
                mock.patch.object(os, "open", no_io), \
                mock.patch.object(os, "listdir", no_io), \
                mock.patch.object(os, "stat", no_io):
            code, out, err = run_main(["--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("audit", out)
        self.assertIn("--require-mode http-capture", out)

    def test_v1_audit_is_not_imported_or_used(self):
        self.assertNotIn("provenance_audit", sys.modules)
        source = read_bytes(os.path.join(HERE, "provenance_audit_v2.py")).decode()
        for text in ("import provenance_audit\n", "import quote_bundle", "import wire_encoding",
                     "import offline_ingest", "import capture_v2_reference"):
            self.assertNotIn(text, source)


class ArgumentTests(Base):
    def test_api_type_and_format_validation_precedes_any_loading(self):
        ws = self.ws().write()
        good = (ws.manifest_path, ws.manifest_sha, ws.prov_sha, CAPTURE)

        class S(str):
            pass

        def call(*args):
            with mock.patch.object(pa, "_load_bundle", side_effect=AssertionError("loaded")), \
                    mock.patch.object(pa, "_load_wire_codec",
                                      side_effect=AssertionError("loaded")):
                try:
                    pa.audit_bundle(*args)
                except pa.AuditFailure as exc:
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
        for value in (None, 1, b"http-capture", S(CAPTURE), "auto", "HTTP-CAPTURE",
                      "", "archived-replay", "http_capture", "capture"):
            with self.subTest(mode=repr(value)):
                self.assertEqual(call(*with_(3, value)), ("arguments", "usage_error", 2))

    def test_no_default_mode(self):
        ws = self.ws().write()
        with self.assertRaises(TypeError):
            pa.audit_bundle(ws.manifest_path, ws.manifest_sha, ws.prov_sha)

    def test_cli_usage_errors_without_echo(self):
        ws = self.ws().write()
        good = ws.cli()
        secret = "SECRETARG"
        bad = [
            [],
            ["frobnicate"],
            ["audit"],
            good + ["--unknown", secret],
            good + ["--manifest", secret],
            good + [secret],
            good[:-2],
            ["--manif" if a == "--manifest" else a for a in good],
            ["--require=" + CAPTURE if a == "--require-mode" else a for a in good],
            ["audit", "--manifest=" + secret] + good[3:],
            ["--help", secret],
            ["-h"],
            ["audit", "--help"],
            ["inspect"] + good[1:],
        ]
        for argv in bad:
            with self.subTest(argv=argv[:3]):
                _, err = self.cli_fail(argv, 2, "arguments", "usage_error")
                self.assertNotIn(secret, err)
        for i in range(1, 9, 2):  # --opt=value form for every option
            argv = list(good)
            argv[i:i + 2] = [argv[i] + "=" + argv[i + 1]]
            self.cli_fail(argv, 2, "arguments", "usage_error")
        dup = ["audit", "--manifest", ws.manifest_path, "--manifest", ws.manifest_path,
               "--expected-provenance-sha256", ws.prov_sha, "--require-mode", CAPTURE]
        self.cli_fail(dup, 2, "arguments", "usage_error")

    def test_cli_command_label(self):
        doc, _ = self.cli_fail([], 2, "arguments", "usage_error")
        self.assertIsNone(doc["command"])
        doc, _ = self.cli_fail(["audit"], 2, "arguments", "usage_error")
        self.assertEqual(doc["command"], "audit")

    def test_cli_bad_hash_mode_and_basename(self):
        ws = self.ws().write()
        argv = ws.cli()
        up = list(argv)
        up[up.index("--expected-manifest-sha256") + 1] = ws.manifest_sha.upper()
        self.cli_fail(up, 2, "arguments", "hash_format_invalid")
        for mode in ("auto", "archived-replay"):
            bad_mode = list(argv)
            bad_mode[-1] = mode
            self.cli_fail(bad_mode, 2, "arguments", "usage_error")
        other = list(argv)
        other[2] = ws.path("universe.json")
        self.cli_fail(other, 2, "arguments", "usage_error")

    def test_arguments_are_not_taken_from_environment(self):
        with mock.patch.dict(os.environ, {"MANIFEST": "x", "REQUIRE_MODE": CAPTURE}):
            self.cli_fail([], 2, "arguments", "usage_error")


class HashBeforeJsonTests(Base):
    def test_bad_provenance_hash_wins_over_bad_json(self):
        ws = self.ws().write(prov_bytes=b"{not json")
        self.expect(ws, "provenance", "hash_mismatch", prov_sha="0" * 64)
        self.expect(ws, "provenance", "json_invalid")

    def test_bad_manifest_hash_wins_over_bad_json(self):
        ws = self.ws().write(manifest_bytes=b"{not json")
        self.expect(ws, "manifest", "hash_mismatch", manifest_sha="0" * 64)
        self.expect(ws, "manifest", "json_invalid")

    def test_both_hashes_are_compared_before_decoding(self):
        ws = self.ws().write(manifest_bytes=b"{bad", prov_bytes=b"{bad")
        self.expect(ws, "provenance", "hash_mismatch", prov_sha="1" * 64)
        self.expect(ws, "manifest", "hash_mismatch", manifest_sha="1" * 64, prov_sha="1" * 64)

    def test_metadata_hash_failure_happens_before_json_and_data_reads(self):
        for kwargs, stage in (({"prov_sha": "2" * 64}, "provenance"),
                              ({"manifest_sha": "2" * 64}, "manifest")):
            ws = self.ws().write()
            probe = Probe()
            with probe.patch():
                self.expect(ws, stage, "hash_mismatch", **kwargs)
            self.assertNotIn("json", probe.events)
            for name in DATA_FILES:
                self.assertNotIn("read:" + name, probe.events)
            self.assertNotIn("normalize", probe.events)
            self.assertNotIn("prepare", probe.events)

    def test_strict_json_failures_in_provenance(self):
        base = canon(self.ws().write().prov).decode()
        dup = base.replace("{", '{"schema": "x",', 1).encode()
        cases = {
            "duplicate key": dup, "NaN": b'{"a": NaN}', "Infinity": b'{"a": Infinity}',
            "overflow": b'{"a": 1e999}', "BOM": BOM + base.encode(),
            "trailing data": base.encode() + b" 1", "empty": b"", "invalid utf8": b"\xff\xfe{}",
        }
        for label, data in cases.items():
            with self.subTest(label):
                ws = self.ws().write(prov_bytes=data)
                self.expect(ws, "provenance", "json_invalid")

    def test_non_object_provenance_json_is_schema_invalid(self):
        for data in (b"[]", b"null", b"1", b'"x"', b"true"):
            with self.subTest(data):
                ws = self.ws().write(prov_bytes=data)
                self.expect(ws, "provenance", "schema_invalid")


class RawFileTests(Base):
    def test_tampered_files_fail_by_raw_hash(self):
        cases = (("universe.json", "universe", "hash_mismatch"),
                 ("twse.txt", "twse", "hash_mismatch"),
                 ("tpex.txt", "tpex", "hash_mismatch"),
                 ("twse.http.bin", "provenance", "provenance_mismatch"),
                 ("tpex.http.bin", "provenance", "provenance_mismatch"))
        for name, stage, code in cases:
            with self.subTest(name):
                ws = self.ws().write()
                with open(ws.path(name), "ab") as fh:
                    fh.write(b" ")
                self.expect(ws, stage, code)

    def test_tampered_metadata_after_hashing(self):
        ws = self.ws().write()
        with open(ws.manifest_path, "ab") as fh:
            fh.write(b" ")
        self.expect(ws, "manifest", "hash_mismatch")
        ws2 = self.ws().write()
        with open(ws2.path("provenance.json"), "ab") as fh:
            fh.write(b" ")
        self.expect(ws2, "provenance", "hash_mismatch")

    def test_missing_files(self):
        cases = (("provenance.json", "provenance"), ("manifest.json", "manifest"),
                 ("universe.json", "universe"), ("twse.http.bin", "twse"),
                 ("tpex.http.bin", "tpex"), ("twse.txt", "twse"), ("tpex.txt", "tpex"))
        for name, stage in cases:
            with self.subTest(name):
                ws = self.ws().write()
                os.remove(ws.path(name))
                self.expect(ws, stage, "file_unreadable")

    def test_symlinks_are_refused(self):
        for name, stage in (("provenance.json", "provenance"), ("twse.http.bin", "twse"),
                            ("tpex.txt", "tpex"), ("universe.json", "universe")):
            with self.subTest(name):
                ws = self.ws().write()
                real = ws.path("real_" + name)
                os.rename(ws.path(name), real)
                os.symlink(real, ws.path(name))
                self.expect(ws, stage, "file_unreadable")

    def test_non_regular_files_are_refused(self):
        for name, stage in (("provenance.json", "provenance"), ("tpex.http.bin", "tpex"),
                            ("twse.txt", "twse")):
            with self.subTest(name):
                ws = self.ws().write()
                os.remove(ws.path(name))
                os.mkfifo(ws.path(name))
                self.expect(ws, stage, "file_not_regular")

    def test_metadata_and_universe_size_limits(self):
        ws = self.ws().write(prov_bytes=b" " * (64 * 1024 + 1))
        self.expect(ws, "provenance", "file_too_large")
        ws2 = self.ws().write(manifest_bytes=b" " * (64 * 1024 + 1))
        self.expect(ws2, "manifest", "file_too_large")
        ws3 = self.ws().write()
        with open(ws3.path("universe.json"), "wb") as fh:
            fh.write(b" " * (256 * 1024 + 1))
        self.expect(ws3, "universe", "file_too_large")

    def test_raw_wire_and_text_8mib_caps_apply_independently(self):
        for name, stage in (("twse.http.bin", "twse"), ("tpex.http.bin", "tpex"),
                            ("twse.txt", "twse"), ("tpex.txt", "tpex")):
            with self.subTest(name):
                ws = self.ws().write()
                with open(ws.path(name), "wb") as fh:
                    fh.write(b"a" * (8 * MIB + 1))
                probe = Probe()
                with probe.patch():
                    self.expect(ws, stage, "file_too_large")
                self.assertNotIn("normalize", probe.events)
                self.assertNotIn("prepare", probe.events)

    def test_exact_8mib_wire_and_text_pass_raw_checks_and_reach_the_parser(self):
        blob = b"a" * (8 * MIB)
        spec = Spec("text/csv", blob, blob, "text/csv", None, "utf-8")
        ws = self.ws(twse=spec).write()
        probe = Probe()
        with probe.patch():
            stage = self.outcome(ws)[0]
        self.assertEqual(probe.events.count("normalize"), 2)
        self.assertEqual(stage, "parse")

    def test_utf8_expansion_over_limit_is_rejected_although_wire_is_within_limit(self):
        wire = b"\xa4\x51" * 3_000_000  # 6 MB wire -> 9 MB UTF-8
        self.assertLess(len(wire), 8 * MIB)
        spec = Spec("text/csv; charset=ms950", wire, b"x\n", "text/csv", "ms950", "cp950")
        ws = self.ws(twse=spec).write()
        self.expect(ws, "decode", "utf8_too_large")

    def test_manifest_requirements(self):
        ws = self.ws(source_date="2008-12-31").write()
        self.expect(ws, "manifest", "schema_invalid")
        ws = self.ws(source_date="2009-01-01").write()
        self.assertNotEqual(self.outcome(ws)[0], "manifest")  # reaches later stages
        ws = self.ws().write(mutate_manifest=put("schema", "offline-quote-input/2"))
        self.expect(ws, "manifest", "schema_invalid")
        ws = self.ws().write(mutate_manifest=put("markets", "twse", "encoding",
                                                 "legacy-string-base64"))
        self.expect(ws, "manifest", "schema_invalid")
        ws = self.ws().write(mutate_manifest=put("markets", "tpex", "path", "tpex.archive"))
        self.expect(ws, "manifest", "schema_invalid")
        ws = self.ws().write(mutate_manifest=put("universe", "path", "other.json"))
        self.expect(ws, "manifest", "schema_invalid")

    def test_manifest_sha_and_text_sha_must_both_match_normalized_bytes(self):
        ws = self.ws().write(mutate_manifest=put("markets", "twse", "sha256", "0" * 64))
        self.expect(ws, "twse", "hash_mismatch")
        # text_sha256 differs from the record -> provenance relation fails first
        ws = self.ws().write(mutate_manifest=put("markets", "twse", "text_sha256", "0" * 64))
        self.expect(ws, "provenance", "provenance_mismatch")
        # both manifest and record agree on a wrong text hash: actual bytes disagree
        ws = self.ws().write(
            mutate_manifest=put("markets", "tpex", "text_sha256", "0" * 64),
            mutate_prov=put("markets", "tpex", "text_sha256", "0" * 64))
        self.expect(ws, "tpex", "text_hash_mismatch")
        ws = self.ws().write(mutate_prov=put("markets", "tpex", "text_sha256", sha(b"q")))
        self.expect(ws, "provenance", "provenance_mismatch")


class WireBindingTests(Base):
    def test_text_must_be_byte_equal_to_decoded_wire(self):
        utf8 = TWSE_TEXT.encode()
        cases = {
            "different text": utf8 + b"\n",
            "bom added to text only": BOM + utf8,
            "crlf text": utf8.replace(b"\n", b"\r\n"),
            "stripped last byte": utf8[:-1],
        }
        for label, text in cases.items():
            with self.subTest(label):
                spec = Spec("text/csv; charset=utf-8", utf8, text, "text/csv", "utf-8",
                            "utf-8")
                ws = self.ws(twse=spec).write()
                self.expect(ws, "decode", "wire_text_mismatch")

    def test_bom_on_wire_is_not_stripped(self):
        utf8 = TWSE_TEXT.encode()
        spec = Spec("text/csv; charset=utf-8", BOM + utf8, utf8, "text/csv", "utf-8", "utf-8")
        ws = self.ws(twse=spec).write()
        self.expect(ws, "decode", "wire_text_mismatch")

    def test_invalid_wire_encoding_and_wrong_declared_codec(self):
        spec = Spec("text/csv; charset=utf-8", b"\xff\xfe\"x\"\n", b"x\n", "text/csv",
                    "utf-8", "utf-8")
        self.expect(self.ws(twse=spec).write(), "decode", "decode_failed")
        # Real CP950 bytes declared as UTF-8.
        cp = TWSE_TEXT_SHI.encode("cp950")
        spec = Spec("text/csv; charset=utf-8", cp, TWSE_TEXT_SHI.encode(), "text/csv",
                    "utf-8", "utf-8")
        self.expect(self.ws(twse=spec, twse_text=TWSE_TEXT_SHI).write(), "decode",
                    "decode_failed")
        # Invalid CP950 (lead byte without a trail byte).
        spec = Spec("text/csv; charset=ms950", b"abc\xa4", b"abc", "text/csv", "ms950", "cp950")
        self.expect(self.ws(twse=spec).write(), "decode", "decode_failed")

    def test_missing_charset_means_utf8_not_cp950(self):
        cp = TWSE_TEXT_SHI.encode("cp950")
        spec = Spec("text/csv", cp, TWSE_TEXT_SHI.encode(), "text/csv", None, "utf-8")
        self.expect(self.ws(twse=spec, twse_text=TWSE_TEXT_SHI).write(), "decode",
                    "decode_failed")

    def test_unknown_or_big5_charsets_are_rejected_before_any_decode(self):
        for header in ("text/csv; charset=big5", "text/csv; charset=950",
                       "text/csv; charset=gbk", "text/html", "text/csv; charset=utf-8; x=1",
                       "text/csv;", "", "x" * 257, "text/csv\n", "text/csv\xe9"):
            with self.subTest(header):
                spec = Spec(header, TWSE_TEXT.encode(), TWSE_TEXT.encode(), "text/csv",
                            "utf-8", "utf-8")
                ws = self.ws(twse=spec).write()
                probe = Probe()
                with probe.patch():
                    self.expect(ws, "provenance", "schema_invalid")
                self.assertNotIn("normalize", probe.events)

    def test_wire_codec_error_mapping_is_fixed(self):
        codec = pa._load_wire_codec()
        E = codec.WireEncodingError
        self.assertEqual(
            (pa._wire_failure(E("body", "decode_failed")).stage,
             pa._wire_failure(E("body", "decode_failed")).code), ("decode", "decode_failed"))
        self.assertEqual(pa._wire_failure(E("body", "utf8_too_large")).code, "utf8_too_large")
        self.assertEqual(pa._wire_failure(E("header", "charset_rejected")).code,
                         "schema_invalid")
        other = pa._wire_failure(E("body", "wire_too_large"))
        self.assertEqual((other.stage, other.code, other.exit_code),
                         ("decode", "unexpected_result", 4))

    def test_codec_result_mismatch_is_unexpected_not_accepted(self):
        # Injection: a codec whose digest disagrees with the bytes it was given.
        ws = self.ws().write()
        real = pa._load_wire_codec

        def liar():
            codec = real()
            orig = codec.normalize_body

            def normalize(wire, header):
                good = orig(wire, header)
                return good._replace(wire_sha256="0" * 64)

            codec.normalize_body = normalize
            return codec

        with mock.patch.object(pa, "_load_wire_codec", liar):
            self.expect(ws, "decode", "unexpected_result", exit_code=4)


class PinTests(Base):
    def copy_runtime(self, name):
        dst = os.path.join(self.tmp, name)
        os.mkdir(dst)
        for fname in ("provenance_audit_v2.py",) + PINNED:
            shutil.copy(os.path.join(HERE, fname), dst)
        shutil.copytree(os.path.join(HERE, "dependencies"), os.path.join(dst, "dependencies"))
        return dst

    def test_pin_constants_and_real_files(self):
        self.assertEqual(
            pa.BUNDLE_SHA256,
            "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d")
        self.assertEqual(
            pa.WIRE_SHA256,
            "0c7bb0ae13f2385aa036cb2c34d12a67a8b9a587d740f74b3b4b1c35c97522a5")
        self.assertEqual(sha(read_bytes(os.path.join(HERE, "quote_bundle.py"))),
                         pa.BUNDLE_SHA256)
        self.assertEqual(sha(read_bytes(os.path.join(HERE, "wire_encoding.py"))),
                         pa.WIRE_SHA256)
        self.assertFalse(os.path.exists(os.path.join(HERE, "capture_v2_reference_pin")))

    def test_untouched_copy_works(self):
        ws = self.ws().write()
        with mock.patch.object(pa, "SCRIPT_DIR", self.copy_runtime("good")):
            self.assertEqual(ws.audit()["status"], "verified")

    def test_every_pinned_file_tamper_is_rejected_before_any_data_read(self):
        targets = [(n,) for n in PINNED] + [("dependencies", n) for n in DEP_FILES]
        missing_manifest = os.path.join(self.tmp, "nowhere", "manifest.json")
        for target in targets:
            with self.subTest(target[-1]):
                root = self.copy_runtime("t_" + target[-1])
                with open(os.path.join(root, *target), "ab") as fh:
                    fh.write(b"\n# tamper\n")
                with mock.patch.object(pa, "SCRIPT_DIR", root):
                    # The pinned layers raise their own failure classes; classify them
                    # through the caller context exactly as the CLI does.
                    ctx = pa._Ctx()
                    with self.assertRaises(Exception) as cm:
                        pa.audit_bundle(missing_manifest, "a" * 64, "b" * 64, CAPTURE, ctx)
                    exc = cm.exception
                    if target[-1] in ("quote_bundle.py", "wire_encoding.py"):
                        self.assertIsInstance(exc, pa.AuditFailure)
                    elif target[-1] == "offline_ingest.py":
                        self.assertIsInstance(exc, ctx.bundle.BundleFailure)
                    else:
                        self.assertIsInstance(exc, ctx.entry.CliFailure)
                    # Missing manifest would be file_unreadable had any data been read.
                    self.assertEqual(pa._classify(exc, ctx),
                                     ("dependencies", "dependency_hash_mismatch", 2))
                    code, out, err = run_main(
                        ["audit", "--manifest", missing_manifest,
                         "--expected-manifest-sha256", "a" * 64,
                         "--expected-provenance-sha256", "b" * 64,
                         "--require-mode", CAPTURE])
                self.assertEqual((code, out), (2, ""))
                doc = json.loads(err)
                self.assertEqual((doc["stage"], doc["code"]),
                                 ("dependencies", "dependency_hash_mismatch"))

    def test_pinned_file_read_rules(self):
        ws = self.ws().write()
        for name in ("quote_bundle.py", "wire_encoding.py"):
            root = self.copy_runtime("rules_" + name)
            path = os.path.join(root, name)
            with mock.patch.object(pa, "SCRIPT_DIR", root):
                os.rename(path, path + ".real")
                self.expect(ws, "dependencies", "file_unreadable")  # missing
                os.symlink(path + ".real", path)
                self.expect(ws, "dependencies", "file_unreadable")  # symlink refused
                os.remove(path)
                with open(path, "wb") as fh:
                    fh.write(b"#" * (256 * 1024 + 1))
                self.expect(ws, "dependencies", "file_too_large")
                os.remove(path)
                os.mkdir(path)
                self.expect(ws, "dependencies", "file_not_regular")

    def test_source_that_matches_its_hash_but_is_invalid_or_incomplete(self):
        ws = self.ws().write()
        for const, name, source in (
                ("BUNDLE_SHA256", "quote_bundle.py", b"def (:\n"),
                ("BUNDLE_SHA256", "quote_bundle.py", b"X = 1\n"),
                ("WIRE_SHA256", "wire_encoding.py", b"def (:\n"),
                ("WIRE_SHA256", "wire_encoding.py", b"PROFILE = 'quote-wire-codec/1'\n")):
            with self.subTest((name, source)):
                root = self.copy_runtime("src_%s_%d" % (name, len(source)))
                with open(os.path.join(root, name), "wb") as fh:
                    fh.write(source)
                with mock.patch.object(pa, "SCRIPT_DIR", root), \
                        mock.patch.object(pa, const, sha(source)):
                    self.expect(ws, "dependencies", "dependency_load_failed")

    def test_sys_modules_and_import_name_poisoning_are_ignored(self):
        ws = self.ws().write()
        fake_wire = types.ModuleType("wire_encoding")
        fake_bundle = types.ModuleType("quote_bundle")
        fake_entry = types.ModuleType("offline_ingest")
        with mock.patch.dict(sys.modules, {"wire_encoding": fake_wire,
                                           "quote_bundle": fake_bundle,
                                           "offline_ingest": fake_entry}):
            self.assertEqual(ws.audit()["status"], "verified")
            vb = ws.verify()
        self.assertIsNot(vb.entry, fake_entry)

    def test_pins_are_reverified_on_every_call(self):
        ws = self.ws().write()
        root = self.copy_runtime("rv")
        with mock.patch.object(pa, "SCRIPT_DIR", root):
            self.assertEqual(ws.audit()["status"], "verified")
            with open(os.path.join(root, "wire_encoding.py"), "ab") as fh:
                fh.write(b"#x\n")
            self.expect(ws, "dependencies", "dependency_hash_mismatch")


class ProvenanceMatrix(Base):
    def test_top_level_keys_and_values(self):
        cases = {}
        for key in TOP_KEYS:
            cases["missing " + key] = (drop(key), "provenance", "schema_invalid")
        cases["extra key"] = (put("extra", 1), "provenance", "schema_invalid")
        cases["v1 replay key"] = (put("recorded_at", SIMULATED_TPEX_DONE), "provenance",
                                  "schema_invalid")
        for value in ("quote-capture-provenance/1", "quote-bundle-provenance/1",
                      "quote-capture-provenance/3", 1, None):
            cases["schema=%r" % (value,)] = (put("schema", value), "provenance",
                                             "schema_invalid")
        for value in ("archived-replay", "live", "", "HTTP-CAPTURE"):
            cases["mode=%r" % (value,)] = (put("mode", value), "provenance", "mode_mismatch")
        for value in (None, 1, ["http-capture"], True):
            cases["mode=%r" % (value,)] = (put("mode", value), "provenance", "schema_invalid")
        for value in ("caller-declared-replay-time", "", None, 1):
            cases["basis=%r" % (value,)] = (put("observation_basis", value), "provenance",
                                            "schema_invalid")
        for value in (SIMULATED_TPEX_DONE, 0, False, ""):
            cases["original_published_at=%r" % (value,)] = (
                put("original_published_at", value), "provenance", "schema_invalid")
        self.run_cases(cases)

    def test_hash_fields_and_manifest_binding(self):
        cases = {}
        for key in ("request_sha256", "manifest_sha256"):
            for value in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, 5, None, True, ""):
                cases["%s=%r" % (key, value)] = (put(key, value), "provenance",
                                                 "schema_invalid")
        cases["manifest hash well-formed but wrong"] = (
            put("manifest_sha256", "0" * 64), "provenance", "provenance_mismatch")
        self.run_cases(cases)

    def test_claims_must_be_exactly_false(self):
        cases = {}
        for key in CLAIM_KEYS:
            cases["missing " + key] = (drop("claims", key), "provenance", "schema_invalid")
            for value in (True, 0, 1, None, "false", [], {}):
                cases["%s=%r" % (key, value)] = (put("claims", key, value), "provenance",
                                                 "schema_invalid")
        cases["extra claim"] = (put("claims", "x", False), "provenance", "schema_invalid")
        for value in ([], None, False, "claims", {}):
            cases["claims=%r" % (value,)] = (put("claims", value), "provenance",
                                             "schema_invalid")
        self.run_cases(cases)

    def test_markets_container(self):
        cases = {}
        for value in ([], None, "x", 1):
            cases["markets=%r" % (value,)] = (put("markets", value), "provenance",
                                              "schema_invalid")
        cases["missing tpex"] = (drop("markets", "tpex"), "provenance", "schema_invalid")
        cases["extra market"] = (put("markets", "otc", {}), "provenance", "schema_invalid")
        cases["swapped names"] = (
            lambda p: p.update(markets={"twse": p["markets"]["tpex"],
                                        "tpex": p["markets"]["twse"]}),
            "provenance", "provenance_mismatch")
        self.run_cases(cases)

    def test_market_record_keys_and_types(self):
        cases = {}
        for market in ("twse", "tpex"):
            for key in RECORD_KEYS:
                cases["%s missing %s" % (market, key)] = (
                    drop("markets", market, key), "provenance", "schema_invalid")
            for old in ("body_sha256", "body_bytes", "content_type_header2"):
                cases["%s v1/extra key %s" % (market, old)] = (
                    put("markets", market, old, 1), "provenance", "schema_invalid")
            for value in (None, [], "x"):
                cases["%s=%r" % (market, value)] = (put("markets", market, value),
                                                    "provenance", "schema_invalid")
            for key in ("profile", "url", "content_type", "codec", "wire_path", "text_path",
                        "content_type_header"):
                for value in (None, 5, 1.5, True, ["x"], {"x": 1}):  # JSON-representable
                    cases["%s %s type %r" % (market, key, value)] = (
                        put("markets", market, key, value), "provenance", "schema_invalid")
            for value in (5, True, ["x"]):
                cases["%s charset type %r" % (market, value)] = (
                    put("markets", market, "charset", value), "provenance", "schema_invalid")
        self.run_cases(cases)

    def test_bytes_valued_string_fields_are_rejected_by_schema_api(self):
        # bytes cannot be written as JSON, so exercise the schema check directly.
        bundle = pa._load_bundle()
        codec = pa._load_wire_codec()
        entry = bundle.load_entry()
        ws = self.ws().write()
        for market in ("twse", "tpex"):
            good = ws.prov["markets"][market]
            for key in ("profile", "url", "content_type", "codec", "wire_path", "text_path",
                        "content_type_header", "charset"):
                with self.subTest((market, key)):
                    item = dict(good)
                    item[key] = b"x"
                    with self.assertRaises(pa.AuditFailure) as cm:
                        pa._record_shape(entry, codec, item)
                    self.assertEqual((cm.exception.stage, cm.exception.code,
                                      cm.exception.exit_code),
                                     ("provenance", "schema_invalid", 2))
            with self.subTest((market, "unchanged record is valid")):
                pa._record_shape(entry, codec, dict(good))

    def test_profiles_and_urls(self):
        twse_url = ("https://www.twse.com.tw/exchangeReport/MI_INDEX"
                    "?response=csv&type=ALLBUT0999&date=20250102")
        tpex_url = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
                    "?id=&response=csv&date=2025/01/02")
        cases = {}
        for market, good in (("twse", twse_url), ("tpex", tpex_url)):
            variants = [
                good.replace("https://", "http://"), good + "&x=1", good + "#frag",
                good + "/", good.replace("https://", "https://user@"),
                good.replace(".tw/", ".tw:443/").replace(".org/", ".org:443/"),
                good.replace("www.", "WWW."), good.upper(), good.lower() + " ",
                " " + good, good.replace("2025", "2024"),
                good.replace("20250102", "2025-01-02").replace("2025/01/02", "2025-01-02"),
                good.replace("response=csv", "response=json"),
                (tpex_url if market == "twse" else twse_url), "",
            ]
            for i, value in enumerate(variants):
                cases["%s url variant %d" % (market, i)] = (
                    put("markets", market, "url", value), "provenance", "provenance_mismatch")
            for value in ("twse-csv-mi-index/1", "tpex-csv-daily-quotes/1",
                          "twse-csv-mi-index/3", "", "TWSE-CSV-MI-INDEX/2",
                          "tpex-csv-daily-quotes/2x",
                          "tpex-csv-daily-quotes/2" if market == "twse"
                          else "twse-csv-mi-index/2"):
                cases["%s profile %r" % (market, value)] = (
                    put("markets", market, "profile", value), "provenance",
                    "provenance_mismatch")
        self.run_cases(cases)

    def test_paths_status_and_numbers(self):
        cases = {}
        for market in ("twse", "tpex"):
            for key, good in (("wire_path", market + ".http.bin"),
                              ("text_path", market + ".txt")):
                for value in (market + ".bin", "./" + good, "/" + good, good.upper(), "",
                              "other.txt", good + " ", "../" + good):
                    cases["%s %s %r" % (market, key, value)] = (
                        put("markets", market, key, value), "provenance",
                        "provenance_mismatch")
            for value in (200.0, True, "200", None):
                cases["%s status %r" % (market, value)] = (
                    put("markets", market, "status", value), "provenance", "schema_invalid")
            for value in (404, 0, 201, 301, 500):
                cases["%s status %r" % (market, value)] = (
                    put("markets", market, "status", value), "provenance",
                    "provenance_mismatch")
            for value in (-1, 60_000_000_001, True, False, 1.0, "1", None, [], 10 ** 30):
                cases["%s elapsed %r" % (market, value)] = (
                    put("markets", market, "elapsed_ns", value), "provenance",
                    "schema_invalid")
        self.run_cases(cases)

    def test_counts_hashes_and_bool_or_float_coercion(self):
        cases = {}
        for market in ("twse", "tpex"):
            spec = Workspace(self.tmp, "probe_" + market).specs[market]
            for key, size in (("wire_bytes", len(spec.wire)), ("text_bytes", len(spec.text))):
                for value in (True, False, float(size), str(size), None, 0, -1, 8 * MIB + 1,
                              [size]):
                    cases["%s %s %r" % (market, key, value)] = (
                        put("markets", market, key, value), "provenance", "schema_invalid")
                for value in (size - 1, size + 1, 1, 8 * MIB):
                    cases["%s %s %r" % (market, key, value)] = (
                        put("markets", market, key, value), "provenance",
                        "provenance_mismatch")
            for key in ("wire_sha256", "text_sha256"):
                for value in ("A" * 64, "a" * 63, 5, None, True, ""):
                    cases["%s %s %r" % (market, key, value)] = (
                        put("markets", market, key, value), "provenance", "schema_invalid")
                cases["%s %s other body" % (market, key)] = (
                    put("markets", market, key, sha(b"other")), "provenance",
                    "provenance_mismatch")
        self.run_cases(cases)

    def test_header_record_must_equal_canonical_parsed_values(self):
        cases = {}
        for market in ("twse", "tpex"):
            for value in ("TEXT/CSV", "text/plain", "application/csv", " text/csv", None, 5):
                cases["%s content_type %r" % (market, value)] = (
                    put("markets", market, "content_type", value), "provenance",
                    "schema_invalid" if type(value) is not str else "provenance_mismatch")
            for value in (None, "UTF-8", "utf8", "ms950", "big5", ""):
                cases["%s charset %r" % (market, value)] = (
                    put("markets", market, "charset", value), "provenance",
                    "provenance_mismatch")
            for value in ("UTF-8", "utf8", "cp950", "big5", ""):
                cases["%s codec %r" % (market, value)] = (
                    put("markets", market, "codec", value), "provenance", "provenance_mismatch")
            # header text is bound to the recorded canonical values (alias header here)
            cases["%s header changed to ms950" % market] = (
                put("markets", market, "content_type_header", "text/csv; charset=ms950"),
                "provenance", "provenance_mismatch")
        self.run_cases(cases)

    def test_charset_none_with_explicit_header_is_a_mismatch(self):
        ws = self.ws(twse="noparam").write(
            mutate_prov=put("markets", "twse", "charset", "utf-8"))
        self.expect(ws, "provenance", "provenance_mismatch")

    def test_timestamps_and_order(self):
        malformed = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000000+00:00",
                     "2026-01-01T00:00:00.00000Z", "2026-13-01T00:00:00.000000Z",
                     "2026-01-01t00:00:00.000000Z", "2026-02-30T00:00:00.000000Z",
                     "2026-01-01T24:00:00.000000Z", "", None, 5, []]
        cases = {}
        for market in ("twse", "tpex"):
            for key in ("started_at", "completed_at"):
                for value in malformed:
                    cases["%s.%s=%r" % (market, key, value)] = (
                        put("markets", market, key, value), "provenance", "schema_invalid")
        cases["twse completed before started"] = (
            put("markets", "twse", "completed_at", "2025-12-31T23:59:59.999999Z"),
            "provenance", "provenance_mismatch")
        cases["tpex started before twse completed"] = (
            put("markets", "tpex", "started_at", "2026-01-01T00:00:00.500000Z"),
            "provenance", "provenance_mismatch")
        cases["tpex completed before tpex started"] = (
            put("markets", "tpex", "completed_at", "2026-01-01T00:00:01.999999Z"),
            "provenance", "provenance_mismatch")
        self.run_cases(cases)

    def test_observed_at_must_equal_tpex_completed_at(self):
        for value in ("2026-01-01T00:00:03.000001Z", SIMULATED_TWSE_DONE):
            ws = self.ws().write(mutate_manifest=put("event", "observed_at", value))
            self.expect(ws, "provenance", "provenance_mismatch")

    def test_manifest_binding_to_actual_digest(self):
        ws = self.ws().write()
        ws2 = self.ws().write(
            mutate_manifest=put("event", "event_id", "22222222-2222-4222-8222-222222222222"))
        self.assertNotEqual(ws2.manifest_sha, ws.manifest_sha)
        ws3 = self.ws().write(mutate_prov=put("manifest_sha256", ws2.manifest_sha))
        self.expect(ws3, "provenance", "provenance_mismatch")

    def test_replay_mode_and_v1_bundle_shapes_are_rejected(self):
        ws = self.ws().write()
        self.cli_fail(ws.cli("archived-replay"), 2, "arguments", "usage_error")

        def v1_shape(p):
            for key in ("mode", "observation_basis", "original_published_at", "markets"):
                del p[key]
            p.update(schema="quote-bundle-provenance/1", mode="archived-replay",
                     recorded_at=SIMULATED_TPEX_DONE,
                     observation_basis="caller-declared-replay-time",
                     original_observed_at=None)

        ws = self.ws().write(mutate_prov=v1_shape)
        self.expect(ws, "provenance", "mode_mismatch")


class OutputAndRedactionTests(Base):
    def test_error_json_has_fixed_labels_only(self):
        ws = self.ws().write()
        argv = ws.cli()
        argv[argv.index("--expected-provenance-sha256") + 1] = "4" * 64
        _, err = self.cli_fail(argv, 2, "provenance", "hash_mismatch")
        for secret in (self.tmp, ws.dir, ws.manifest_sha, "4" * 64, "Traceback", "manifest.json"):
            self.assertNotIn(secret, err)
        self.assertEqual(json.loads(err)["command"], "audit")

    def test_decode_errors_do_not_leak_header_body_or_path(self):
        spec = Spec("text/csv; charset=ms950", b"SECRETBODY\xa4", b"x", "text/csv", "ms950",
                    "cp950")
        ws = self.ws(twse=spec).write()
        _, err = self.cli_fail(ws.cli(), 2, "decode", "decode_failed")
        for secret in ("SECRETBODY", "ms950", "text/csv", self.tmp):
            self.assertNotIn(secret, err)

    def test_unexpected_exception_is_redacted_exit_4(self):
        ws = self.ws().write()
        with mock.patch.object(pa, "_load_bundle",
                               side_effect=RuntimeError("SECRETMSG /secret/path")):
            _, err = self.cli_fail(ws.cli(), 4, "dependencies", "unexpected")
        self.assertNotIn("SECRETMSG", err)
        self.assertNotIn("/secret/path", err)

    def test_interrupt_is_130(self):
        ws = self.ws().write()
        with mock.patch.object(pa, "_load_wire_codec", side_effect=KeyboardInterrupt):
            self.cli_fail(ws.cli(), 130, "dependencies", "interrupted")

    def test_unknown_labels_are_mapped_to_bounded_enum(self):
        ctx = pa._Ctx()
        ctx.stage = "internal"
        exc = pa.AuditFailure("somewhere", "SECRET_CODE", 7)
        self.assertEqual(pa._classify(exc, ctx), ("internal", "unexpected", 4))
        exc = pa.AuditFailure("manifest", "hash_mismatch", 3)
        self.assertEqual(pa._classify(exc, ctx), ("manifest", "hash_mismatch", 4))
        for code in ("decode_failed", "utf8_too_large", "wire_text_mismatch"):
            self.assertIn(code, pa.CODES)

    def test_pinned_failures_are_classified_via_loaded_objects(self):
        ctx = pa._Ctx()
        bundle = pa._load_bundle()
        codec = pa._load_wire_codec()
        entry = bundle.load_entry()
        ctx.bundle, ctx.entry, ctx.codec = bundle, entry, codec
        ctx.stage = "decode"
        self.assertEqual(
            pa._classify(entry.CliFailure("manifest", "schema_invalid", 2), ctx),
            ("manifest", "schema_invalid", 2))
        self.assertEqual(
            pa._classify(entry.CliFailure("connect", "connection_failed", 3), ctx),
            ("internal", "unexpected", 4))
        self.assertEqual(
            pa._classify(bundle.BundleFailure("dependencies", "dependency_hash_mismatch"), ctx),
            ("dependencies", "dependency_hash_mismatch", 2))
        self.assertEqual(
            pa._classify(codec.WireEncodingError("body", "decode_failed"), ctx),
            ("decode", "decode_failed", 2))
        self.assertEqual(
            pa._classify(codec.WireEncodingError("body", "SECRET"), ctx),
            ("decode", "unexpected_result", 4))
        self.assertEqual(pa._classify(ValueError("SECRET"), ctx)[1:], ("unexpected", 4))
        # A foreign class with the same name is not trusted.
        fake = type("CliFailure", (Exception,), {})
        self.assertEqual(pa._classify(fake("x"), ctx)[1:], ("unexpected", 4))

    def test_stdout_failure_is_exit_4_with_fixed_stderr(self):
        ws = self.ws().write()

        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                pass

        err = io.StringIO()
        with contextlib.redirect_stdout(Broken()), contextlib.redirect_stderr(err):
            rc = pa.main(ws.cli())
        self.assertEqual(rc, 4)
        doc = json.loads(err.getvalue())
        self.assertEqual((doc["stage"], doc["code"]), ("output", "output_failed"))
        self.assertEqual(set(doc), {"schema", "command", "status", "stage", "code"})

    def test_stderr_failure_still_returns_exit_code(self):
        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                pass

        with contextlib.redirect_stderr(Broken()):
            self.assertEqual(pa.main([]), 2)


if __name__ == "__main__":
    unittest.main()
