"""Tests for provenance_audit.py (author-written; NOT executed by the author).

Real pinned parser/entry are used for every data check.  Patches are used only to
observe reads/ordering, to prove the environment/network is unused, and to inject
failures; each such test says so.  No subprocess, network or database.

All http-capture timestamps below are SIMULATED values (SIMULATED_*), used only to
exercise format and ordering rules; they are not real exchange captures.

``unittest.TestCase.fail`` is inherited and never overridden by a helper here.
"""

import base64
import collections
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import socket
import stat
import struct
import tempfile
import unittest
from unittest import mock

import provenance_audit as pa
import quote_bundle  # pinned; used only to run the existing `inspect` for comparison

HERE = os.path.dirname(os.path.realpath(__file__))

REPLAY = "archived-replay"
CAPTURE = "http-capture"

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
RECORDED_AT = "2026-01-01T00:00:00.000000Z"  # caller-declared replay time
REQUEST_SHA = "ab" * 32  # format only; the request bytes are never available

SIMULATED_TWSE_START = "2026-01-01T00:00:00.000000Z"
SIMULATED_TWSE_DONE = "2026-01-01T00:00:01.000000Z"
SIMULATED_TPEX_START = "2026-01-01T00:00:02.000000Z"
SIMULATED_TPEX_DONE = "2026-01-01T00:00:03.000000Z"

CLAIM_KEYS = ("historical_availability_verified", "source_authenticity_verified",
              "production_deployed")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canon(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=True, indent=2,
                       allow_nan=False) + "\n").encode("ascii")


def archive_of(text):
    payload = text.encode("utf-8")
    raw = b"\x80\x02X" + struct.pack("<I", len(payload)) + payload + b"q\x00."
    return base64.b64encode(raw)


def read_bytes(path):
    return pathlib.Path(path).read_bytes()


def snapshot(root):
    """Names, bytes, mode and mtime of everything below root (incl. root)."""
    result = {}
    for base, dirs, files in os.walk(root):
        for name in sorted(dirs + files):
            path = os.path.join(base, name)
            info = os.lstat(path)
            data = read_bytes(path) if stat.S_ISREG(info.st_mode) else None
            result[os.path.relpath(path, root)] = (info.st_mode, info.st_mtime_ns, data)
    return result


class Workspace:
    """One bundle directory: five files, built independently of the code under test."""

    def __init__(self, root, name="w", mode=REPLAY, twse="utf8", tpex="utf8",
                 source_date="2025-01-02"):
        self.dir = os.path.join(root, name)
        os.mkdir(self.dir)
        self.mode = mode
        self.source_date = source_date
        self.observed_at = RECORDED_AT if mode == REPLAY else SIMULATED_TPEX_DONE
        self.bodies = {}
        for market, enc, text in (("twse", twse, TWSE_TEXT), ("tpex", tpex, TPEX_TEXT)):
            if enc == "utf8":
                path, data, encoding = market + ".txt", text.encode("utf-8"), "utf8"
            else:
                path, data, encoding = market + ".archive", archive_of(text), "legacy-string-base64"
            self.bodies[market] = {
                "path": path, "encoding": encoding, "sha256": sha(data),
                "text_sha256": sha(text.encode("utf-8")), "data": data,
            }

    def base_manifest(self):
        return {
            "schema": "offline-quote-input/1",
            "event": {"event_id": EVENT_ID, "source_date": self.source_date, "revision": 1,
                      "parent_event_id": None, "observed_at": self.observed_at},
            "universe": {"path": "universe.json", "sha256": sha(UNIVERSE_RAW)},
            "markets": {m: {k: v for k, v in b.items() if k != "data"}
                        for m, b in self.bodies.items()},
        }

    def market_provenance(self, market, started, completed):
        date = self.source_date
        url = (
            "https://www.twse.com.tw/exchangeReport/MI_INDEX?response=csv&type=ALLBUT0999&date="
            + date.replace("-", "")
            if market == "twse" else
            "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?id=&response=csv&date="
            + date.replace("-", "/")
        )
        data = self.bodies[market]["data"]
        return {
            "profile": "twse-csv-mi-index/1" if market == "twse" else "tpex-csv-daily-quotes/1",
            "url": url, "started_at": started, "completed_at": completed,
            "elapsed_ns": 123456789, "status": 200, "content_type": "text/csv",
            "body_sha256": sha(data), "body_bytes": len(data),
        }

    def base_provenance(self, manifest_sha):
        claims = {k: False for k in CLAIM_KEYS}
        if self.mode == REPLAY:
            return {
                "schema": "quote-bundle-provenance/1", "mode": REPLAY,
                "recorded_at": RECORDED_AT, "observation_basis": "caller-declared-replay-time",
                "original_observed_at": None, "request_sha256": REQUEST_SHA,
                "manifest_sha256": manifest_sha, "claims": claims,
            }
        return {
            "schema": "quote-capture-provenance/1", "mode": CAPTURE,
            "observation_basis": "local-receive-clock", "original_published_at": None,
            "request_sha256": REQUEST_SHA, "manifest_sha256": manifest_sha,
            "markets": {
                "twse": self.market_provenance("twse", SIMULATED_TWSE_START, SIMULATED_TWSE_DONE),
                "tpex": self.market_provenance("tpex", SIMULATED_TPEX_START, SIMULATED_TPEX_DONE),
            },
            "claims": claims,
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
        if prov_bytes is None:
            prov_bytes = canon(prov)
        self.prov_bytes = prov_bytes
        self.prov_sha = sha(prov_bytes)
        with open(os.path.join(self.dir, "universe.json"), "wb") as fh:
            fh.write(UNIVERSE_RAW)
        for b in self.bodies.values():
            with open(os.path.join(self.dir, b["path"]), "wb") as fh:
                fh.write(b["data"])
        with open(os.path.join(self.dir, "manifest.json"), "wb") as fh:
            fh.write(self.manifest_bytes)
        with open(os.path.join(self.dir, "provenance.json"), "wb") as fh:
            fh.write(prov_bytes)
        self.manifest_path = os.path.join(self.dir, "manifest.json")
        return self

    def audit(self, mode=None, manifest_sha=None, prov_sha=None):
        return pa.audit_bundle(
            self.manifest_path,
            self.manifest_sha if manifest_sha is None else manifest_sha,
            self.prov_sha if prov_sha is None else prov_sha,
            self.mode if mode is None else mode,
        )

    def cli(self, mode=None):
        return ["audit", "--manifest", self.manifest_path,
                "--expected-manifest-sha256", self.manifest_sha,
                "--expected-provenance-sha256", self.prov_sha,
                "--require-mode", self.mode if mode is None else mode]


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = pa.main(argv)
    return code, out.getvalue(), err.getvalue()


class Probe:
    """Wraps the pinned entry (patching only observes; behaviour is unchanged)."""

    def __init__(self, tweak=None):
        self.real = pa._load_pinned_bundle
        self.events = []
        self.tweak = tweak

    def loader(self):
        bundle = self.real()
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
            if self.tweak is not None:
                self.tweak(entry)
            return entry

        bundle.load_entry = load_entry
        return bundle

    def patch(self):
        return mock.patch.object(pa, "_load_pinned_bundle", self.loader)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pa-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.count = 0

    def ws(self, mode=REPLAY, **kw):
        self.count += 1
        return Workspace(self.tmp, "w%d" % self.count, mode, **kw)

    def outcome(self, ws, mode=None, **kw):
        """(stage, code, exit_code) of the fixed-label failure the audit raises."""
        try:
            ws.audit(mode, **kw)
        except Exception as exc:  # noqa: BLE001 - labels are asserted below
            return (getattr(exc, "stage", None), getattr(exc, "code", None),
                    getattr(exc, "exit_code", None))
        self.fail("audit unexpectedly succeeded")

    def expect(self, ws, stage, code, mode=None, exit_code=2, **kw):
        self.assertEqual(self.outcome(ws, mode, **kw), (stage, code, exit_code))

    def cli_ok(self, argv):
        code, out, err = run_main(argv)
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(out.count("\n"), 1)
        return json.loads(out)

    def cli_fail(self, argv, exit_code, stage, code):
        rc, out, err = run_main(argv)
        self.assertEqual(rc, exit_code)
        self.assertEqual(out, "")
        self.assertEqual(err.count("\n"), 1)
        doc = json.loads(err)
        self.assertEqual(set(doc), {"schema", "command", "status", "stage", "code"})
        self.assertEqual(doc["schema"], "quote-provenance-audit-error/1")
        self.assertEqual(doc["status"], "error")
        self.assertEqual((doc["stage"], doc["code"]), (stage, code))
        return doc, err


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


class ValidTests(Base):
    EXPECTED_KEYS = {
        "schema", "command", "status", "mode", "observation_basis", "manifest_sha256",
        "provenance_sha256", "request_sha256", "request_bytes_verified",
        "provenance_consistency_verified", "database_write_enforced", "prepared",
        "parser_report", "claims",
    }

    def check_result(self, ws, res, mode, basis):
        self.assertEqual(set(res), self.EXPECTED_KEYS)
        self.assertEqual(res["schema"], "quote-provenance-audit/1")
        self.assertEqual((res["command"], res["status"]), ("audit", "verified"))
        self.assertEqual(res["mode"], mode)
        self.assertEqual(res["observation_basis"], basis)
        self.assertEqual(res["manifest_sha256"], sha(read_bytes(ws.manifest_path)))
        self.assertEqual(res["provenance_sha256"],
                         sha(read_bytes(os.path.join(ws.dir, "provenance.json"))))
        self.assertEqual(res["request_sha256"], REQUEST_SHA)
        self.assertIs(res["request_bytes_verified"], False)
        self.assertIs(res["provenance_consistency_verified"], True)
        self.assertIs(res["database_write_enforced"], False)
        self.assertEqual(res["claims"], {k: False for k in CLAIM_KEYS})
        for key in CLAIM_KEYS:
            self.assertIs(res["claims"][key], False)

    def test_replay_text_archive_mixed_agree_with_real_parser(self):
        results = []
        for i, (a, b) in enumerate((("utf8", "utf8"), ("archive", "archive"),
                                    ("utf8", "archive"))):
            ws = self.ws(REPLAY, twse=a, tpex=b).write()
            res = ws.audit()
            self.check_result(ws, res, REPLAY, "caller-declared-replay-time")
            results.append(res)
        self.assertEqual(results[0]["prepared"]["submitted"], 2)
        self.assertEqual(results[0]["parser_report"]["selected_rows"], 2)
        for res in results[1:]:
            self.assertEqual(res["prepared"], results[0]["prepared"])
            self.assertEqual(res["parser_report"], results[0]["parser_report"])

    def test_capture_success_matches_replay_data(self):
        replay = self.ws(REPLAY).write().audit()
        ws = self.ws(CAPTURE).write()
        res = ws.audit()
        self.check_result(ws, res, CAPTURE, "local-receive-clock")
        self.assertEqual(res["parser_report"]["selected_rows"], 2)
        self.assertEqual(res["prepared"]["submitted"], replay["prepared"]["submitted"])

    def test_prepared_and_report_identical_to_existing_inspect(self):
        for mode in (REPLAY, CAPTURE):
            ws = self.ws(mode).write()
            res = ws.audit()
            entry = quote_bundle.load_entry()
            ins = entry.run_inspect(ws.manifest_path, ws.manifest_sha, entry.Context())
            self.assertEqual(res["prepared"], ins["prepared"])
            self.assertEqual(res["parser_report"], ins["parser_report"])
            self.assertEqual(res["claims"], ins["claims"])
            self.assertEqual(res["manifest_sha256"], ins["manifest_sha256"])

    def test_capture_wall_clock_and_elapsed_are_independent(self):
        cases = {
            "all equal timestamps": (
                lambda p: [p["markets"][m].update(started_at=SIMULATED_TWSE_START,
                                                  completed_at=SIMULATED_TWSE_START)
                           for m in ("twse", "tpex")],
                lambda m: m["event"].update(observed_at=SIMULATED_TWSE_START)),
            "elapsed far smaller than wall interval": (
                put("markets", "twse", "elapsed_ns", 5), None),
            "elapsed far larger than wall interval": (
                put("markets", "tpex", "elapsed_ns", 60_000_000_000), None),
            "elapsed zero": (put("markets", "twse", "elapsed_ns", 0), None),
        }
        for label, (mut, mman) in cases.items():
            with self.subTest(label):
                ws = self.ws(CAPTURE)
                if mman is not None:
                    ws.observed_at = SIMULATED_TWSE_START
                ws.write(mutate_prov=mut, mutate_manifest=mman)
                self.assertEqual(ws.audit()["status"], "verified")

    def test_all_allowed_content_types(self):
        for ctype in ("text/csv", "application/csv", "text/plain", "application/octet-stream"):
            with self.subTest(ctype):
                ws = self.ws(CAPTURE).write(
                    mutate_prov=put("markets", "twse", "content_type", ctype))
                self.assertEqual(ws.audit()["status"], "verified")

    def test_arbitrary_request_hash_is_format_only(self):
        for mode in (REPLAY, CAPTURE):
            ws = self.ws(mode).write(mutate_prov=put("request_sha256", "0" * 64))
            res = ws.audit()
            self.assertEqual(res["request_sha256"], "0" * 64)
            self.assertIs(res["request_bytes_verified"], False)

    def test_cli_success_one_json_line_and_option_order_free(self):
        ws = self.ws(REPLAY).write()
        argv = ws.cli()
        pairs = [argv[i:i + 2] for i in range(1, 9, 2)]
        reordered = ["audit"] + [x for pair in reversed(pairs) for x in pair]
        first = self.cli_ok(argv)
        second = self.cli_ok(reordered)
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "verified")

    def test_inputs_are_read_exactly_once_after_dependency_bootstrap(self):
        for mode in (REPLAY, CAPTURE):
            ws = self.ws(mode).write()
            probe = Probe()
            with probe.patch():
                ws.audit()
            events = probe.events
            reads = collections.Counter(e for e in events if e.startswith("read:"))
            # Dependency reads come from load_pinned_dependencies; classify explicitly.
            dependency_names = {"read:archive.py", "read:quotes.py", "read:ingestion.py",
                                "read:receipts.py"}
            input_names = {"read:manifest.json", "read:provenance.json", "read:universe.json",
                           "read:twse.txt", "read:tpex.txt"}
            dependency_reads = {k: v for k, v in reads.items() if k in dependency_names}
            input_reads = {k: v for k, v in reads.items() if k in input_names}
            # Any other read is unexpected and must fail here, not be ignored.
            self.assertEqual(set(reads) - dependency_names - input_names, set())
            self.assertEqual(set(dependency_reads), dependency_names)
            self.assertEqual(set(input_reads), input_names)
            self.assertTrue(all(v == 1 for v in dependency_reads.values()), reads)
            self.assertTrue(all(v == 1 for v in input_reads.values()), reads)
            self.assertEqual(events[:2], ["entry", "deps"])
            first_input = min(events.index(n) for n in input_names)
            for name in dependency_names:
                self.assertLess(events.index(name), first_input)
            first_json = events.index("json")
            self.assertLess(events.index("read:manifest.json"), first_json)
            self.assertLess(events.index("read:provenance.json"), first_json)
            self.assertEqual(events[-1], "prepare")
            self.assertEqual(events.count("prepare"), 1)


class VerifyBundleTests(Base):
    def verify(self, ws, mode=None):
        return pa.verify_bundle(ws.manifest_path, ws.manifest_sha, ws.prov_sha,
                                ws.mode if mode is None else mode)

    def test_fields_and_result_equal_audit_for_both_modes(self):
        for mode in (REPLAY, CAPTURE):
            with self.subTest(mode):
                ws = self.ws(mode).write()
                vb = self.verify(ws)
                self.assertIsInstance(vb, pa.VerifiedBundle)
                self.assertEqual(vb._fields, ("result", "entry", "dependencies", "inputs",
                                              "prepared"))
                self.assertEqual(vb.result, ws.audit())
                self.assertIs(vb.result["prepared"], vb.prepared.prepared)
                self.assertIs(vb.result["parser_report"], vb.prepared.report)
                self.assertEqual(vb.inputs.manifest_sha256, ws.manifest_sha)

    def test_prepared_event_and_rows_match_result_digest(self):
        for mode in (REPLAY, CAPTURE):
            with self.subTest(mode):
                ws = self.ws(mode).write()
                vb = self.verify(ws)
                described = vb.dependencies.receipts.prepare_event(
                    vb.prepared.event, vb.prepared.rows)
                self.assertEqual(described["payload_sha256"],
                                 vb.result["prepared"]["payload_sha256"])
                self.assertEqual(described["submitted"], vb.result["prepared"]["submitted"])

    def test_single_read_and_single_prepare_retained(self):
        for mode in (REPLAY, CAPTURE):
            with self.subTest(mode):
                ws = self.ws(mode).write()
                probe = Probe()
                with probe.patch():
                    vb = self.verify(ws)
                reads = collections.Counter(e for e in probe.events if e.startswith("read:"))
                for name in ("manifest.json", "provenance.json", "universe.json"):
                    self.assertEqual(reads["read:" + name], 1)
                self.assertEqual(sum(reads[k] for k in ("read:twse.txt", "read:tpex.txt")), 2)
                self.assertEqual(probe.events.count("prepare"), 1)
                self.assertEqual(probe.events.count("deps"), 1)
                self.assertEqual(vb.inputs.markets["twse"].data, ws.bodies["twse"]["data"])
                self.assertEqual(vb.inputs.markets["tpex"].data, ws.bodies["tpex"]["data"])

    def test_retained_payload_survives_disk_replacement_without_reads(self):
        for mode in (REPLAY, CAPTURE):
            with self.subTest(mode):
                ws = self.ws(mode).write()
                vb = self.verify(ws)
                expected = vb.result["prepared"]["payload_sha256"]
                # Replace/delete the on-disk files after verification.
                for name in ("twse.txt", "universe.json"):
                    with open(os.path.join(ws.dir, name), "wb") as fh:
                        fh.write(b"replaced")
                os.remove(os.path.join(ws.dir, "tpex.txt"))
                os.remove(os.path.join(ws.dir, "provenance.json"))

                def no_read(*a, **k):
                    raise AssertionError("filesystem read after verification")

                with mock.patch.object(vb.entry, "read_bounded_file", no_read), \
                        mock.patch.object(os, "open", no_read):
                    described = vb.dependencies.receipts.prepare_event(
                        vb.prepared.event, vb.prepared.rows)
                self.assertEqual(described["payload_sha256"], expected)
                # Scope: proves retained verified bytes only; not DB enforcement and
                # not protection against a trusted caller mutating the returned objects.

    def test_bad_provenance_returns_no_verified_bundle(self):
        for mode in (REPLAY, CAPTURE):
            with self.subTest(mode):
                ws = self.ws(mode).write(mutate_prov=put("claims", "production_deployed", True))
                result = None
                with self.assertRaises(pa.AuditFailure) as cm:
                    result = self.verify(ws)
                self.assertIsNone(result)
                self.assertEqual((cm.exception.stage, cm.exception.code),
                                 ("provenance", "schema_invalid"))

    def test_audit_bundle_delegates_with_same_context(self):
        ws = self.ws(REPLAY).write()
        ctx = pa._Ctx()
        sentinel = pa.VerifiedBundle({"x": 1}, None, None, None, None)
        with mock.patch.object(pa, "verify_bundle", return_value=sentinel) as m:
            out = pa.audit_bundle(ws.manifest_path, ws.manifest_sha, ws.prov_sha, REPLAY, ctx)
        self.assertIs(out, sentinel.result)
        self.assertIs(m.call_args[0][4], ctx)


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

        for mode in (REPLAY, CAPTURE):
            ws = self.ws(mode).write()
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

    def test_failure_paths_also_leave_tree_unchanged(self):
        ws = self.ws(CAPTURE).write(mutate_prov=put("markets", "twse", "status", 404))
        before = snapshot(self.tmp)
        self.expect(ws, "provenance", "provenance_mismatch")
        self.assertEqual(snapshot(self.tmp), before)

    def test_poisoned_environment_and_network_are_unused(self):
        env = {k: "SENTINEL" for k in (
            "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER",
            "POSTGRES_PASSWORD", "PGHOST", "PGPASSWORD", "DATABASE_URL",
            "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY")}

        def no_network(*a, **k):
            raise AssertionError("network used")

        for mode in (REPLAY, CAPTURE):
            ws = self.ws(mode).write()
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(socket.socket, "connect", no_network), \
                    mock.patch.object(socket, "create_connection", no_network), \
                    mock.patch.object(socket, "getaddrinfo", no_network):
                self.assertEqual(ws.audit()["status"], "verified")
                for key, value in env.items():
                    self.assertEqual(os.environ[key], value)  # neither scrubbed nor consumed


class ModeTests(Base):
    def test_explicit_mode_mismatch_is_not_autodetected(self):
        replay = self.ws(REPLAY).write()
        capture = self.ws(CAPTURE).write()
        self.expect(replay, "provenance", "mode_mismatch", mode=CAPTURE)
        self.expect(capture, "provenance", "mode_mismatch", mode=REPLAY)
        self.cli_fail(replay.cli(CAPTURE), 2, "provenance", "mode_mismatch")

    def test_unknown_or_nonstring_sidecar_mode_is_schema_invalid(self):
        for value in ("live", "", None, 1, ["archived-replay"]):
            with self.subTest(repr(value)):
                ws = self.ws(REPLAY).write(mutate_prov=put("mode", value))
                self.expect(ws, "provenance", "schema_invalid")


class ArgumentTests(Base):
    def test_api_type_and_format_validation_precedes_any_loading(self):
        ws = self.ws(REPLAY).write()
        good = (ws.manifest_path, ws.manifest_sha, ws.prov_sha, REPLAY)

        class S(str):
            pass

        def call(*args):
            with mock.patch.object(pa, "_load_pinned_bundle",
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
        for value in (None, 1, b"archived-replay", S(REPLAY), "auto", "ARCHIVED-REPLAY",
                      "", "replay", "http_capture"):
            with self.subTest(mode=repr(value)):
                self.assertEqual(call(*with_(3, value)), ("arguments", "usage_error", 2))

    def test_cli_usage_errors_without_echo(self):
        ws = self.ws(REPLAY).write()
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
            ["--require=" + REPLAY if a == "--require-mode" else a for a in good],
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
        # equals form with a real value for every option
        for i in range(1, 9, 2):
            argv = list(good)
            argv[i:i + 2] = [argv[i] + "=" + argv[i + 1]]
            self.cli_fail(argv, 2, "arguments", "usage_error")
        # two options given as the same option twice (one missing) is a duplicate
        dup = ["audit", "--manifest", ws.manifest_path, "--manifest", ws.manifest_path,
               "--expected-provenance-sha256", ws.prov_sha, "--require-mode", REPLAY]
        self.cli_fail(dup, 2, "arguments", "usage_error")

    def test_cli_command_label(self):
        doc, _ = self.cli_fail([], 2, "arguments", "usage_error")
        self.assertIsNone(doc["command"])
        doc, _ = self.cli_fail(["audit"], 2, "arguments", "usage_error")
        self.assertEqual(doc["command"], "audit")

    def test_cli_bad_hash_mode_and_basename(self):
        ws = self.ws(REPLAY).write()
        argv = ws.cli()
        up = list(argv)
        up[up.index("--expected-manifest-sha256") + 1] = ws.manifest_sha.upper()
        self.cli_fail(up, 2, "arguments", "hash_format_invalid")
        bad_mode = list(argv)
        bad_mode[-1] = "auto"
        self.cli_fail(bad_mode, 2, "arguments", "usage_error")
        other = list(argv)
        other[2] = os.path.join(ws.dir, "universe.json")
        self.cli_fail(other, 2, "arguments", "usage_error")

    def test_help_loads_nothing_and_does_no_io(self):
        def no_io(*a, **k):
            raise AssertionError("io")

        with mock.patch.object(pa, "_load_pinned_bundle", side_effect=AssertionError("load")), \
                mock.patch.object(os, "open", no_io), \
                mock.patch.object(os, "listdir", no_io), \
                mock.patch.object(os, "stat", no_io):
            code, out, err = run_main(["--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("audit", out)
        self.assertIn("--require-mode", out)

    def test_arguments_are_not_taken_from_environment(self):
        with mock.patch.dict(os.environ, {"MANIFEST": "x", "REQUIRE_MODE": REPLAY}):
            self.cli_fail([], 2, "arguments", "usage_error")


class HashBeforeJsonTests(Base):
    def test_bad_provenance_hash_wins_over_bad_json(self):
        ws = self.ws(REPLAY).write(prov_bytes=b"{not json")
        self.expect(ws, "provenance", "hash_mismatch", prov_sha="0" * 64)
        self.expect(ws, "provenance", "json_invalid")  # right hash: now the JSON fails

    def test_bad_manifest_hash_wins_over_bad_json(self):
        ws = self.ws(REPLAY).write(manifest_bytes=b"{not json")
        self.expect(ws, "manifest", "hash_mismatch", manifest_sha="0" * 64)
        self.expect(ws, "manifest", "json_invalid")

    def test_both_hashes_are_compared_before_decoding(self):
        ws = self.ws(REPLAY).write(manifest_bytes=b"{bad", prov_bytes=b"{bad")
        # Wrong provenance hash with undecodable manifest: hash error, not json error.
        self.expect(ws, "provenance", "hash_mismatch", prov_sha="1" * 64)
        self.expect(ws, "manifest", "hash_mismatch", manifest_sha="1" * 64, prov_sha="1" * 64)

    def test_provenance_hash_checked_before_any_json_decode_or_input_read(self):
        ws = self.ws(REPLAY).write()
        probe = Probe()
        with probe.patch():
            self.expect(ws, "provenance", "hash_mismatch", prov_sha="2" * 64)
        self.assertNotIn("json", probe.events)
        self.assertNotIn("read:universe.json", probe.events)
        self.assertNotIn("prepare", probe.events)

    def test_manifest_hash_mismatch_cli_stage_is_manifest(self):
        ws = self.ws(REPLAY).write()
        argv = ws.cli()
        argv[argv.index("--expected-manifest-sha256") + 1] = "3" * 64
        self.cli_fail(argv, 2, "manifest", "hash_mismatch")

    def test_strict_json_failures_in_provenance(self):
        base = canon(self.ws(REPLAY).write().prov).decode()
        dup = base.replace("{", '{"schema": "x",', 1).encode()
        cases = {
            "duplicate key": dup,
            "NaN": b'{"a": NaN}',
            "Infinity": b'{"a": Infinity}',
            "-Infinity": b'{"a": -Infinity}',
            "overflow": b'{"a": 1e999}',
            "BOM": b"\xef\xbb\xbf" + base.encode(),
            "trailing data": base.encode() + b" 1",
            "empty": b"",
            "invalid utf8": b"\xff\xfe{}",
            "whitespace only at the 64KiB limit": b" " * (64 * 1024),
        }
        for label, data in cases.items():
            with self.subTest(label):
                ws = self.ws(REPLAY).write(prov_bytes=data)
                self.expect(ws, "provenance", "json_invalid")

    def test_non_object_provenance_json_is_schema_invalid(self):
        for data in (b"[]", b"null", b"1", b'"x"', b"true"):
            with self.subTest(data):
                ws = self.ws(REPLAY).write(prov_bytes=data)
                self.expect(ws, "provenance", "schema_invalid")


class RawFileTests(Base):
    def test_tampered_companion_files_fail_by_raw_hash(self):
        for name, stage in (("universe.json", "universe"), ("twse.txt", "twse"),
                            ("tpex.txt", "tpex")):
            with self.subTest(name):
                ws = self.ws(REPLAY).write()
                with open(os.path.join(ws.dir, name), "ab") as fh:
                    fh.write(b" ")
                self.expect(ws, stage, "hash_mismatch")

    def test_tampered_manifest_or_provenance_after_hashing(self):
        ws = self.ws(REPLAY).write()
        with open(ws.manifest_path, "ab") as fh:
            fh.write(b" ")
        self.expect(ws, "manifest", "hash_mismatch")
        ws2 = self.ws(REPLAY).write()
        with open(os.path.join(ws2.dir, "provenance.json"), "ab") as fh:
            fh.write(b" ")
        self.expect(ws2, "provenance", "hash_mismatch")

    def test_text_hash_mismatch_for_archive_is_reported_by_prepare(self):
        ws = self.ws(REPLAY, twse="archive", tpex="archive").write(
            mutate_manifest=put("markets", "twse", "text_sha256", "2" * 64))
        self.expect(ws, "twse", "text_hash_mismatch")

    def test_missing_files(self):
        for name, stage in (("provenance.json", "provenance"), ("manifest.json", "manifest"),
                            ("universe.json", "universe"), ("twse.txt", "twse")):
            with self.subTest(name):
                ws = self.ws(REPLAY).write()
                os.remove(os.path.join(ws.dir, name))
                self.expect(ws, stage, "file_unreadable")

    def test_symlinks_are_refused(self):
        for name, stage in (("provenance.json", "provenance"), ("twse.txt", "twse"),
                            ("universe.json", "universe")):
            with self.subTest(name):
                ws = self.ws(REPLAY).write()
                real = os.path.join(ws.dir, "real_" + name)
                os.rename(os.path.join(ws.dir, name), real)
                os.symlink(real, os.path.join(ws.dir, name))
                self.expect(ws, stage, "file_unreadable")
        ws = self.ws(REPLAY).write()
        link_dir = os.path.join(self.tmp, "linkdir")
        os.mkdir(link_dir)
        os.symlink(ws.manifest_path, os.path.join(link_dir, "manifest.json"))
        os.symlink(os.path.join(ws.dir, "provenance.json"),
                   os.path.join(link_dir, "provenance.json"))
        try:
            pa.audit_bundle(os.path.join(link_dir, "manifest.json"), ws.manifest_sha,
                            ws.prov_sha, REPLAY)
        except Exception as exc:  # noqa: BLE001
            self.assertEqual((exc.stage, exc.code), ("manifest", "file_unreadable"))
        else:
            self.fail("symlinked manifest accepted")

    def test_non_regular_files_are_refused(self):
        ws = self.ws(REPLAY).write()
        path = os.path.join(ws.dir, "provenance.json")
        os.remove(path)
        os.mkdir(path)
        self.expect(ws, "provenance", "file_not_regular")
        ws2 = self.ws(REPLAY).write()
        path2 = os.path.join(ws2.dir, "provenance.json")
        os.remove(path2)
        os.mkfifo(path2)
        self.expect(ws2, "provenance", "file_not_regular")
        ws3 = self.ws(REPLAY).write()
        path3 = os.path.join(ws3.dir, "tpex.txt")
        os.remove(path3)
        os.mkdir(path3)
        self.expect(ws3, "tpex", "file_not_regular")

    def test_size_limits(self):
        ws = self.ws(REPLAY).write(prov_bytes=b" " * (64 * 1024 + 1))
        self.expect(ws, "provenance", "file_too_large")
        ws2 = self.ws(REPLAY).write(manifest_bytes=b" " * (64 * 1024 + 1))
        self.expect(ws2, "manifest", "file_too_large")

    def test_market_size_limit_comes_from_the_pinned_entry(self):
        # Observation hook: shrink the entry's UTF-8 cap to prove it governs the read.
        ws = self.ws(REPLAY).write()
        probe = Probe(tweak=lambda entry: setattr(entry, "UTF8_BODY_MAX_BYTES", 10))
        with probe.patch():
            self.expect(ws, "twse", "file_too_large")
        self.assertNotIn("prepare", probe.events)


class PinTamperTests(Base):
    def copy_runtime(self, name):
        dst = os.path.join(self.tmp, name)
        os.mkdir(dst)
        for fname in ("provenance_audit.py", "quote_bundle.py", "offline_ingest.py"):
            shutil.copy(os.path.join(HERE, fname), dst)
        shutil.copytree(os.path.join(HERE, "dependencies"), os.path.join(dst, "dependencies"))
        return dst

    def test_untouched_copy_works(self):
        ws = self.ws(REPLAY).write()
        with mock.patch.object(pa, "SCRIPT_DIR", self.copy_runtime("good")):
            self.assertEqual(ws.audit()["status"], "verified")

    def test_bundle_entry_and_each_dependency_tamper(self):
        ws = self.ws(REPLAY).write()
        targets = [("quote_bundle.py",), ("offline_ingest.py",)] + [
            ("dependencies", n + ".py") for n in ("archive", "quotes", "ingestion", "receipts")]
        for target in targets:
            with self.subTest(target[-1]):
                root = self.copy_runtime("t_" + target[-1])
                with open(os.path.join(root, *target), "ab") as fh:
                    fh.write(b"\n# tamper\n")
                with mock.patch.object(pa, "SCRIPT_DIR", root):
                    self.expect(ws, "dependencies", "dependency_hash_mismatch")
                    code, out, err = run_main(ws.cli())
                self.assertEqual((code, out), (2, ""))
                doc = json.loads(err)
                self.assertEqual((doc["stage"], doc["code"]),
                                 ("dependencies", "dependency_hash_mismatch"))

    def test_bundle_read_rules(self):
        ws = self.ws(REPLAY).write()
        root = self.copy_runtime("rules")
        path = os.path.join(root, "quote_bundle.py")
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

    def test_bundle_reverified_on_every_call(self):
        ws = self.ws(REPLAY).write()
        root = self.copy_runtime("rv")
        with mock.patch.object(pa, "SCRIPT_DIR", root):
            self.assertEqual(ws.audit()["status"], "verified")
            with open(os.path.join(root, "quote_bundle.py"), "ab") as fh:
                fh.write(b"#x\n")
            self.expect(ws, "dependencies", "dependency_hash_mismatch")

    def test_pin_constant_is_the_documented_value(self):
        self.assertEqual(
            pa.BUNDLE_SHA256,
            "ae562cedae91f23b075fe4c866abf4f8eb8fdbb139b6b7929f92f03cdb28dc9d")
        self.assertEqual(sha(read_bytes(os.path.join(HERE, "quote_bundle.py"))),
                         pa.BUNDLE_SHA256)


class ReplayProvenanceMatrix(Base):
    TOP_KEYS = ("schema", "mode", "recorded_at", "observation_basis", "original_observed_at",
                "request_sha256", "manifest_sha256", "claims")

    def run_cases(self, cases):
        for label, (mutation, stage, code) in cases.items():
            with self.subTest(label):
                ws = self.ws(REPLAY).write(mutate_prov=mutation)
                self.expect(ws, stage, code)

    def test_missing_extra_and_wrong_type_fields(self):
        cases = {}
        for key in self.TOP_KEYS:
            cases["missing " + key] = (drop(key), "provenance", "schema_invalid")
        cases["extra key"] = (put("extra", 1), "provenance", "schema_invalid")
        cases["extra key in claims"] = (put("claims", "extra", False), "provenance",
                                        "schema_invalid")
        cases["schema value"] = (put("schema", "quote-bundle-provenance/2"), "provenance",
                                 "schema_invalid")
        cases["schema type"] = (put("schema", 1), "provenance", "schema_invalid")
        cases["basis value"] = (put("observation_basis", "local-receive-clock"), "provenance",
                                "schema_invalid")
        cases["basis type"] = (put("observation_basis", None), "provenance", "schema_invalid")
        for value in ("2026-01-01T00:00:00.000000Z", 0, False, ""):
            cases["original_observed_at=%r" % (value,)] = (
                put("original_observed_at", value), "provenance", "schema_invalid")
        cases["capture-only key"] = (put("original_published_at", None), "provenance",
                                     "schema_invalid")
        self.run_cases(cases)

    def test_claims_must_be_exactly_false(self):
        cases = {}
        for key in CLAIM_KEYS:
            cases["missing " + key] = (drop("claims", key), "provenance", "schema_invalid")
            for value in (True, 0, 1, None, "false", "False", [], {}):
                cases["%s=%r" % (key, value)] = (put("claims", key, value), "provenance",
                                                 "schema_invalid")
        for value in ([], None, False, "claims", {}):
            cases["claims=%r" % (value,)] = (put("claims", value), "provenance",
                                             "schema_invalid")
        self.run_cases(cases)

    def test_hash_fields(self):
        cases = {}
        for key in ("request_sha256", "manifest_sha256"):
            for value in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, 5, None, True, ""):
                cases["%s=%r" % (key, value)] = (put(key, value), "provenance", "schema_invalid")
        cases["manifest hash well-formed but wrong"] = (
            put("manifest_sha256", "0" * 64), "provenance", "provenance_mismatch")
        self.run_cases(cases)

    def test_recorded_at(self):
        cases = {}
        for value in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000000+00:00",
                      "2026-13-01T00:00:00.000000Z", "2026-01-01T00:00:00.00000Z",
                      "2026-01-01T00:00:00.0000000Z", "2026-01-01T00:00:00.000000z",
                      "2026-01-01 00:00:00.000000Z", " 2026-01-01T00:00:00.000000Z",
                      "2026-01-01T24:00:00.000000Z", "2026-02-30T00:00:00.000000Z",
                      None, 0, [], ""):
            cases["recorded_at=%r" % (value,)] = (put("recorded_at", value), "provenance",
                                                  "schema_invalid")
        cases["valid but different"] = (put("recorded_at", "2026-01-01T00:00:00.000001Z"),
                                        "provenance", "provenance_mismatch")
        self.run_cases(cases)

    def test_manifest_observed_at_must_equal_recorded_at(self):
        ws = self.ws(REPLAY).write(
            mutate_manifest=put("event", "observed_at", "2026-01-01T00:00:00.000001Z"))
        self.expect(ws, "provenance", "provenance_mismatch")

    def test_manifest_binding_to_actual_digest(self):
        ws = self.ws(REPLAY).write()
        # A second, valid manifest with a different digest (different event id).
        ws2 = self.ws(REPLAY).write(
            mutate_manifest=put("event", "event_id", "22222222-2222-4222-8222-222222222222"))
        self.assertNotEqual(ws2.manifest_sha, ws.manifest_sha)
        self.assertEqual(ws2.audit()["manifest_sha256"], ws2.manifest_sha)
        # Provenance naming the other manifest's digest is rejected for this bundle.
        ws3 = self.ws(REPLAY).write(mutate_prov=put("manifest_sha256", ws2.manifest_sha))
        self.expect(ws3, "provenance", "provenance_mismatch")

    def test_malformed_provenance_never_reaches_prepare(self):
        for mutation in (drop("claims"), put("claims", "production_deployed", True),
                         put("recorded_at", "2026-01-01T00:00:00Z"),
                         put("manifest_sha256", "0" * 64)):
            ws = self.ws(REPLAY).write(mutate_prov=mutation)
            probe = Probe()
            with probe.patch():
                self.assertEqual(self.outcome(ws)[0], "provenance")
            self.assertNotIn("prepare", probe.events)


class CaptureProvenanceMatrix(Base):
    TOP_KEYS = ("schema", "mode", "observation_basis", "original_published_at",
                "request_sha256", "manifest_sha256", "markets", "claims")
    MARKET_KEYS = ("profile", "url", "started_at", "completed_at", "elapsed_ns", "status",
                   "content_type", "body_sha256", "body_bytes")

    def run_cases(self, cases, **ws_kw):
        for label, (mutation, stage, code) in cases.items():
            with self.subTest(label):
                ws = self.ws(CAPTURE, **ws_kw).write(mutate_prov=mutation)
                self.expect(ws, stage, code)

    def test_missing_extra_and_wrong_type_top_level(self):
        cases = {}
        for key in self.TOP_KEYS:
            cases["missing " + key] = (drop(key), "provenance", "schema_invalid")
        cases["extra"] = (put("extra", 1), "provenance", "schema_invalid")
        cases["replay-only key"] = (put("recorded_at", "2026-01-01T00:00:00.000000Z"),
                                    "provenance", "schema_invalid")
        cases["schema"] = (put("schema", "quote-capture-provenance/2"), "provenance",
                           "schema_invalid")
        cases["basis"] = (put("observation_basis", "caller-declared-replay-time"),
                          "provenance", "schema_invalid")
        for value in ("2026-01-01T00:00:00.000000Z", 0, False):
            cases["original_published_at=%r" % (value,)] = (
                put("original_published_at", value), "provenance", "schema_invalid")
        for value in ([], None, "x", 1):
            cases["markets=%r" % (value,)] = (put("markets", value), "provenance",
                                              "schema_invalid")
        cases["markets missing tpex"] = (drop("markets", "tpex"), "provenance", "schema_invalid")
        cases["markets extra"] = (
            put("markets", "otc", {}), "provenance", "schema_invalid")
        cases["markets swapped names"] = (
            lambda p: p.update(markets={"twse": p["markets"]["tpex"],
                                        "tpex": p["markets"]["twse"]}),
            "provenance", "provenance_mismatch")
        cases["manifest hash wrong"] = (put("manifest_sha256", "0" * 64), "provenance",
                                        "provenance_mismatch")
        self.run_cases(cases)

    def test_claims_must_be_exactly_false(self):
        cases = {}
        for key in CLAIM_KEYS:
            cases["missing " + key] = (drop("claims", key), "provenance", "schema_invalid")
            for value in (True, 0, None, "false"):
                cases["%s=%r" % (key, value)] = (put("claims", key, value), "provenance",
                                                 "schema_invalid")
        cases["extra claim"] = (put("claims", "x", False), "provenance", "schema_invalid")
        self.run_cases(cases)

    def test_market_object_keys_and_types(self):
        cases = {}
        for market in ("twse", "tpex"):
            for key in self.MARKET_KEYS:
                cases["%s missing %s" % (market, key)] = (
                    drop("markets", market, key), "provenance", "schema_invalid")
            cases[market + " extra key"] = (put("markets", market, "extra", 1), "provenance",
                                            "schema_invalid")
            for value in (None, [], "x"):
                cases["%s=%r" % (market, value)] = (put("markets", market, value), "provenance",
                                                    "schema_invalid")
        self.run_cases(cases)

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
            for value in (None, 5, ["x"]):
                cases["%s url type %r" % (market, value)] = (
                    put("markets", market, "url", value), "provenance", "schema_invalid")
            for value in ("twse-csv-mi-index/2", "tpex-csv-daily-quotes/1x", "",
                          "TWSE-CSV-MI-INDEX/1"):
                cases["%s profile %r" % (market, value)] = (
                    put("markets", market, "profile", value), "provenance",
                    "provenance_mismatch")
            cases[market + " profile of the other market"] = (
                put("markets", market, "profile",
                    "tpex-csv-daily-quotes/1" if market == "twse" else "twse-csv-mi-index/1"),
                "provenance", "provenance_mismatch")
            for value in (None, 5, ["x"]):
                cases["%s profile type %r" % (market, value)] = (
                    put("markets", market, "profile", value), "provenance", "schema_invalid")
        self.run_cases(cases)

    def test_source_date_before_2009_has_no_expected_url(self):
        ws = self.ws(CAPTURE, source_date="2008-12-31").write()
        self.expect(ws, "provenance", "provenance_mismatch")
        ws2 = self.ws(CAPTURE, source_date="2009-01-01").write()
        # Reaches prepare (the real parser then rejects the 2009 date vs. the fixture text).
        self.assertNotEqual(self.outcome(ws2)[:1], ("provenance",))

    def test_timestamps_and_order(self):
        malformed = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000000+00:00",
                     "2026-01-01T00:00:00.00000Z", "2026-13-01T00:00:00.000000Z",
                     "2026-01-01t00:00:00.000000Z", "", None, 5, []]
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
            ws = self.ws(CAPTURE).write(mutate_manifest=put("event", "observed_at", value))
            self.expect(ws, "provenance", "provenance_mismatch")

    def test_elapsed_status_content_type(self):
        cases = {}
        for market in ("twse", "tpex"):
            for value in (-1, 60_000_000_001, True, False, 1.0, "1", None, [], 10 ** 30):
                cases["%s elapsed %r" % (market, value)] = (
                    put("markets", market, "elapsed_ns", value), "provenance", "schema_invalid")
            for value in (200.0, True, "200", None):
                cases["%s status %r" % (market, value)] = (
                    put("markets", market, "status", value), "provenance", "schema_invalid")
            for value in (404, 0, 201, 301, 500):
                cases["%s status %r" % (market, value)] = (
                    put("markets", market, "status", value), "provenance", "provenance_mismatch")
            for value in ("text/csv; charset=utf-8", "TEXT/CSV", "text/html", "", " text/csv",
                          "application/json", "text/csv;"):
                cases["%s content_type %r" % (market, value)] = (
                    put("markets", market, "content_type", value), "provenance",
                    "provenance_mismatch")
            for value in (None, 5, ["text/csv"]):
                cases["%s content_type type %r" % (market, value)] = (
                    put("markets", market, "content_type", value), "provenance",
                    "schema_invalid")
        self.run_cases(cases)

    def test_body_hash_and_size(self):
        cases = {}
        for market in ("twse", "tpex"):
            size = len(self.ws(CAPTURE).bodies[market]["data"])
            for value in ("A" * 64, "a" * 63, 5, None, True):
                cases["%s sha %r" % (market, value)] = (
                    put("markets", market, "body_sha256", value), "provenance", "schema_invalid")
            cases[market + " sha of other body"] = (
                put("markets", market, "body_sha256", sha(b"other")), "provenance",
                "provenance_mismatch")
            for value in (True, False, float(size), str(size), None, 0, -1, 8 * 1024 * 1024 + 1):
                cases["%s bytes %r" % (market, value)] = (
                    put("markets", market, "body_bytes", value), "provenance", "schema_invalid")
            for value in (size - 1, size + 1, 1):
                cases["%s bytes %r" % (market, value)] = (
                    put("markets", market, "body_bytes", value), "provenance",
                    "provenance_mismatch")
        self.run_cases(cases)

    def test_market_encoding_must_be_utf8(self):
        for twse, tpex in (("archive", "utf8"), ("utf8", "archive"), ("archive", "archive")):
            ws = self.ws(CAPTURE, twse=twse, tpex=tpex).write()
            self.expect(ws, "provenance", "provenance_mismatch")

    def test_manifest_raw_digest_is_checked_against_read_bytes_not_only_manifest(self):
        # body_sha256 equals a *different* body that the manifest does not reference.
        ws = self.ws(CAPTURE).write(
            mutate_prov=put("markets", "tpex", "body_sha256", sha(TWSE_TEXT.encode())))
        self.expect(ws, "provenance", "provenance_mismatch")

    def test_malformed_capture_provenance_never_reaches_prepare(self):
        for mutation in (put("markets", "twse", "status", 404),
                         put("markets", "tpex", "elapsed_ns", -1),
                         drop("markets", "twse", "url")):
            ws = self.ws(CAPTURE).write(mutate_prov=mutation)
            probe = Probe()
            with probe.patch():
                self.assertEqual(self.outcome(ws)[0], "provenance")
            self.assertNotIn("prepare", probe.events)


class OutputAndRedactionTests(Base):
    def test_error_json_has_fixed_labels_only(self):
        ws = self.ws(REPLAY).write()
        argv = ws.cli()
        argv[argv.index("--expected-provenance-sha256") + 1] = "4" * 64
        _, err = self.cli_fail(argv, 2, "provenance", "hash_mismatch")
        for secret in (self.tmp, ws.dir, ws.manifest_sha, "4" * 64, "Traceback", "manifest.json"):
            self.assertNotIn(secret, err)
        self.assertEqual(json.loads(err)["command"], "audit")

    def test_file_error_does_not_leak_paths(self):
        ws = self.ws(REPLAY).write()
        os.remove(os.path.join(ws.dir, "provenance.json"))
        _, err = self.cli_fail(ws.cli(), 2, "provenance", "file_unreadable")
        self.assertNotIn(self.tmp, err)

    def test_unexpected_exception_is_redacted_exit_4(self):
        ws = self.ws(REPLAY).write()
        with mock.patch.object(pa, "_load_pinned_bundle",
                               side_effect=RuntimeError("SECRETMSG /secret/path")):
            _, err = self.cli_fail(ws.cli(), 4, "dependencies", "unexpected")
        self.assertNotIn("SECRETMSG", err)
        self.assertNotIn("/secret/path", err)

    def test_interrupt_is_130(self):
        ws = self.ws(REPLAY).write()
        with mock.patch.object(pa, "_load_pinned_bundle", side_effect=KeyboardInterrupt):
            self.cli_fail(ws.cli(), 130, "dependencies", "interrupted")

    def test_unknown_labels_are_mapped_to_bounded_enum(self):
        ctx = pa._Ctx()
        ctx.stage = "internal"
        exc = pa.AuditFailure("somewhere", "SECRET_CODE", 7)
        self.assertEqual(pa._classify(exc, ctx), ("internal", "unexpected", 4))
        exc = pa.AuditFailure("manifest", "hash_mismatch", 3)
        self.assertEqual(pa._classify(exc, ctx), ("manifest", "hash_mismatch", 4))

    def test_pinned_failures_are_classified_with_bounded_stage(self):
        # Real pinned CliFailure / BundleFailure instances, no value passthrough.
        ctx = pa._Ctx()
        bundle = pa._load_pinned_bundle()
        entry = bundle.load_entry()
        ctx.bundle, ctx.entry = bundle, entry
        self.assertEqual(
            pa._classify(entry.CliFailure("manifest", "schema_invalid", 2), ctx),
            ("manifest", "schema_invalid", 2))
        self.assertEqual(
            pa._classify(entry.CliFailure("connect", "connection_failed", 3), ctx),
            ("internal", "unexpected", 4))
        self.assertEqual(
            pa._classify(bundle.BundleFailure("dependencies", "dependency_hash_mismatch"), ctx),
            ("dependencies", "dependency_hash_mismatch", 2))
        self.assertEqual(pa._classify(ValueError("SECRET"), ctx)[1:], ("unexpected", 4))

    def test_stdout_failure_is_exit_4_with_fixed_stderr(self):
        ws = self.ws(REPLAY).write()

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

    def test_success_result_is_serializable_ascii_and_compact(self):
        ws = self.ws(REPLAY).write()
        code, out, err = run_main(ws.cli())
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.isascii())
        self.assertEqual(out, json.dumps(json.loads(out), ensure_ascii=True,
                                         separators=(",", ":")) + "\n")
        self.assertNotIn(self.tmp, out)


if __name__ == "__main__":
    unittest.main()
