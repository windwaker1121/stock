"""Focused tests for quote_bundle.py (author-written; NOT executed by the author).

Real pinned parser/entry are used for all data checks.  Fakes/patches are used
only to inject filesystem failures, and those tests say so.  No network or
database is used; psycopg2 is imported only to prove it is never called.
"""

import base64
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import stat
import struct
import sys
import tempfile
import unittest
from unittest import mock

import quote_bundle

HERE = os.path.dirname(os.path.realpath(__file__))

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
UNIVERSE_RAW = b'[ "2330",\r\n  "6488" ]\r\n'  # CRLF on purpose: must be preserved
EVENT_ID = "11111111-1111-4111-8111-111111111111"
RECORDED_AT = "2026-01-01T00:00:00.000000Z"


def read_bytes(path):
    return pathlib.Path(path).read_bytes()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def archive_of(text):
    payload = text.encode("utf-8")
    raw = b"\x80\x02X" + struct.pack("<I", len(payload)) + payload + b"q\x00."
    return base64.b64encode(raw)


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = quote_bundle.main(argv)
    return code, out.getvalue(), err.getvalue()


class Workspace:
    """Writes a request + inputs into a fresh directory."""

    def __init__(self, root, name="in", twse="utf8", tpex="utf8", universe=UNIVERSE_RAW):
        self.dir = os.path.join(root, name)
        os.mkdir(self.dir)
        self.universe = universe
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
        self.request = self.default_request()

    def default_request(self):
        return {
            "schema": "quote-bundle-request/1",
            "mode": "archived-replay",
            "recorded_at": RECORDED_AT,
            "event": {"event_id": EVENT_ID, "source_date": "2025-01-02",
                      "revision": 1, "parent_event_id": None},
            "universe": {"path": "universe.json", "sha256": sha(self.universe)},
            "markets": {m: {k: v for k, v in b.items() if k != "data"}
                        for m, b in self.bodies.items()},
        }

    def write(self, request_bytes=None):
        with open(os.path.join(self.dir, "universe.json"), "wb") as fh:
            fh.write(self.universe)
        for b in self.bodies.values():
            with open(os.path.join(self.dir, b["path"]), "wb") as fh:
                fh.write(b["data"])
        if request_bytes is None:
            request_bytes = json.dumps(self.request, indent=1).encode("utf-8")
        self.request_path = os.path.join(self.dir, "request.json")
        with open(self.request_path, "wb") as fh:
            fh.write(request_bytes)
        self.request_bytes = request_bytes
        self.request_sha = sha(request_bytes)
        return self

    def argv(self, out, expected=None):
        return ["build", "--request", self.request_path,
                "--expected-request-sha256", expected or self.request_sha, "--output", out]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qb-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def out(self, name="out"):
        return os.path.join(self.tmp, name)

    def ok(self, ws, name="out"):
        code, out, err = run_main(ws.argv(self.out(name)))
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(out.count("\n"), 1)
        return json.loads(out)

    def fail(self, argv, code, error_code, partial=False):
        rc, out, err = run_main(argv)
        self.assertEqual(rc, code)
        self.assertEqual(out, "")
        self.assertEqual(err.count("\n"), 1)
        doc = json.loads(err)
        self.assertEqual(set(doc), {"schema", "command", "status", "stage", "code",
                                    "output_may_be_partial"})
        self.assertEqual(doc["schema"], "quote-bundle-error/1")
        self.assertEqual(doc["code"], error_code)
        self.assertIs(doc["output_may_be_partial"], partial)
        return doc, err


class ValidBundleTests(Base):
    def test_real_parser_text_archive_and_mixed_agree(self):
        results = []
        for i, (a, b) in enumerate((("utf8", "utf8"), ("archive", "archive"), ("utf8", "archive"))):
            ws = Workspace(self.tmp, "in%d" % i, a, b).write()
            res = self.ok(ws, "out%d" % i)
            results.append(res)
            names = sorted(os.listdir(self.out("out%d" % i)))
            exp = sorted(["universe.json", "provenance.json", "manifest.json",
                          ws.bodies["twse"]["path"], ws.bodies["tpex"]["path"]])
            self.assertEqual(names, exp)
        self.assertEqual(results[0]["prepared"]["submitted"], 2)
        self.assertEqual(results[0]["parser_report"]["selected_rows"], 2)
        for res in results[1:]:
            self.assertEqual(res["prepared"], results[0]["prepared"])
            self.assertEqual(res["parser_report"], results[0]["parser_report"])

    def test_exact_bytes_hashes_modes_and_result(self):
        ws = Workspace(self.tmp).write()
        before = {n: read_bytes(os.path.join(ws.dir, n)) for n in os.listdir(ws.dir)}
        res = self.ok(ws)
        out = self.out()
        read = lambda n: read_bytes(os.path.join(out, n))
        self.assertEqual(read("universe.json"), UNIVERSE_RAW)
        self.assertEqual(read("twse.txt"), TWSE_TEXT.encode())
        self.assertEqual(read("tpex.txt"), TPEX_TEXT.encode())
        # Independently built canonical manifest / provenance.
        req = ws.request
        manifest = {
            "schema": "offline-quote-input/1",
            "event": dict(req["event"], observed_at=RECORDED_AT),
            "universe": req["universe"],
            "markets": req["markets"],
        }
        mbytes = (json.dumps(manifest, sort_keys=True, ensure_ascii=True, indent=2,
                             allow_nan=False) + "\n").encode()
        self.assertEqual(read("manifest.json"), mbytes)
        prov = {
            "schema": "quote-bundle-provenance/1", "mode": "archived-replay",
            "recorded_at": RECORDED_AT, "observation_basis": "caller-declared-replay-time",
            "original_observed_at": None, "request_sha256": ws.request_sha,
            "manifest_sha256": sha(mbytes),
            "claims": {"historical_availability_verified": False,
                       "source_authenticity_verified": False, "production_deployed": False},
        }
        pbytes = (json.dumps(prov, sort_keys=True, ensure_ascii=True, indent=2,
                             allow_nan=False) + "\n").encode()
        self.assertEqual(read("provenance.json"), pbytes)
        self.assertNotIn("provenance", json.loads(mbytes))
        self.assertEqual(set(res), {"schema", "command", "status", "request_sha256",
                                    "manifest_sha256", "provenance_sha256", "prepared",
                                    "parser_report", "claims"})
        self.assertEqual((res["schema"], res["command"], res["status"]),
                         ("quote-bundle-result/1", "build", "created"))
        self.assertEqual(res["manifest_sha256"], sha(mbytes))
        self.assertEqual(res["provenance_sha256"], sha(pbytes))
        self.assertEqual(res["request_sha256"], ws.request_sha)
        self.assertFalse(any(res["claims"].values()))
        self.assertNotIn(".manifest.pending", os.listdir(out))
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode) & ~0o700, 0)
        for n in os.listdir(out):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(out, n)).st_mode) & ~0o600, 0)
        after = {n: read_bytes(os.path.join(ws.dir, n)) for n in os.listdir(ws.dir)}
        self.assertEqual(before, after)  # inputs untouched

    def test_default_options_are_not_read_from_environment(self):
        code, out, err = run_main([])
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(json.loads(err)["code"], "usage_error")


class RejectBeforeReservationTests(Base):
    def assert_no_output(self, name="out"):
        self.assertFalse(os.path.lexists(self.out(name)))

    def test_hash_and_content_rejections(self):
        ws = Workspace(self.tmp).write()
        self.fail(ws.argv(self.out(), "0" * 64), 2, "hash_mismatch")
        self.fail(ws.argv(self.out(), "ABC"), 2, "hash_format_invalid")
        self.assert_no_output()

        # raw market hash wrong (request hash is right)
        ws2 = Workspace(self.tmp, "in2")
        ws2.request["markets"]["tpex"]["sha256"] = "1" * 64
        ws2.write()
        self.fail(ws2.argv(self.out("o2")), 2, "hash_mismatch")
        # text hash wrong
        ws3 = Workspace(self.tmp, "in3", "archive", "archive")
        ws3.request["markets"]["twse"]["text_sha256"] = "2" * 64
        ws3.write()
        self.fail(ws3.argv(self.out("o3")), 2, "text_hash_mismatch")
        # invalid calendar date
        ws4 = Workspace(self.tmp, "in4")
        ws4.request["event"]["source_date"] = "2025-02-30"
        ws4.write()
        self.fail(ws4.argv(self.out("o4")), 2, "schema_invalid")
        # zero selected rows (universe holds an id absent from both sources)
        uni = b'["999999"]'
        ws5 = Workspace(self.tmp, "in5", universe=uni).write()
        self.fail(ws5.argv(self.out("o5")), 2, "no_selected_rows")
        for n in ("o2", "o3", "o4", "o5"):
            self.assert_no_output(n)

    def test_request_shape_rejections(self):
        cases = {}
        ws = Workspace(self.tmp, "base")
        good = ws.request

        def variant(**changes):
            doc = json.loads(json.dumps(good))
            doc.update(changes)
            return json.dumps(doc).encode()

        cases["json_invalid"] = [b"{not json", b'{"a":1,"a":2}', b"\xef\xbb\xbf{}"]
        cases["schema_invalid"] = [
            variant(extra=1),
            variant(mode="live"),
            variant(schema="quote-bundle-request/2"),
            variant(recorded_at="2026-01-01T00:00:00Z"),
            variant(recorded_at="2026-01-01T00:00:00.000000+00:00"),
            variant(recorded_at="2026-13-01T00:00:00.000000Z"),
            json.dumps({k: v for k, v in good.items() if k != "mode"}).encode(),
        ]
        extra_event = json.loads(json.dumps(good))
        extra_event["event"]["observed_at"] = RECORDED_AT
        cases["schema_invalid"].append(json.dumps(extra_event).encode())
        for code, bodies in cases.items():
            for i, body in enumerate(bodies):
                w = Workspace(self.tmp, "w%s%d" % (code[:2], i)).write(body)
                name = "o%s%d" % (code[:2], i)
                self.fail(w.argv(self.out(name)), 2, code)
                self.assert_no_output(name)

    def test_oversized_request_rejected(self):
        ws = Workspace(self.tmp).write(b" " * (64 * 1024 + 1))
        self.fail(ws.argv(self.out()), 2, "file_too_large")
        self.assert_no_output()

    def test_poisoned_database_environment_is_never_used(self):
        import psycopg2  # fixed runtime dependency; failure here is a real failure
        ws = Workspace(self.tmp).write()
        env = {k: "SENTINEL" for k in (
            "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER",
            "POSTGRES_PASSWORD", "PGHOST", "PGPASSWORD", "DATABASE_URL")}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(psycopg2, "connect", side_effect=AssertionError("db")) as conn:
            self.ok(ws)
            self.assertFalse(conn.called)
            for key, value in env.items():
                self.assertEqual(os.environ[key], value)  # not scrubbed / consumed


class PinTamperTests(Base):
    def copy_runtime(self, name):
        dst = os.path.join(self.tmp, name)
        os.mkdir(dst)
        shutil.copy(os.path.join(HERE, "offline_ingest.py"), dst)
        shutil.copytree(os.path.join(HERE, "dependencies"), os.path.join(dst, "dependencies"))
        return dst

    def test_untouched_copy_works_and_tampering_is_rejected(self):
        ws = Workspace(self.tmp).write()
        good = self.copy_runtime("good")
        with mock.patch.object(quote_bundle, "SCRIPT_DIR", good):
            self.ok(ws, "ok")

        entry_bad = self.copy_runtime("entry_bad")
        with open(os.path.join(entry_bad, "offline_ingest.py"), "ab") as fh:
            fh.write(b"\n# tamper\n")
        with mock.patch.object(quote_bundle, "SCRIPT_DIR", entry_bad):
            self.fail(ws.argv(self.out("o1")), 2, "dependency_hash_mismatch")

        for name in ("archive", "quotes", "ingestion", "receipts"):
            root = self.copy_runtime("dep_" + name)
            with open(os.path.join(root, "dependencies", name + ".py"), "ab") as fh:
                fh.write(b"\n# tamper\n")
            with mock.patch.object(quote_bundle, "SCRIPT_DIR", root):
                self.fail(ws.argv(self.out("o_" + name)), 2, "dependency_hash_mismatch")
            self.assertFalse(os.path.lexists(self.out("o_" + name)))
        self.assertFalse(os.path.lexists(self.out("o1")))

    def test_entry_reverified_on_every_invocation(self):
        ws = Workspace(self.tmp).write()
        root = self.copy_runtime("rv")
        with mock.patch.object(quote_bundle, "SCRIPT_DIR", root):
            self.ok(ws, "first")
            with open(os.path.join(root, "offline_ingest.py"), "ab") as fh:
                fh.write(b"#x\n")
            self.fail(ws.argv(self.out("second")), 2, "dependency_hash_mismatch")


class OutputTargetTests(Base):
    def test_existing_file_dir_symlink_refused_and_unchanged(self):
        ws = Workspace(self.tmp).write()
        f = self.out("file")
        with open(f, "wb") as fh:
            fh.write(b"keep")
        d = self.out("dir")
        os.mkdir(d)
        victim = self.out("victim")
        os.mkdir(victim)
        link = self.out("link")
        os.symlink(victim, link)
        dangling = self.out("dangling")
        os.symlink(self.out("nowhere"), dangling)
        for target in (f, d, link, dangling):
            self.fail(ws.argv(target), 3, "output_exists")
        self.assertEqual(read_bytes(f), b"keep")
        self.assertEqual(os.listdir(d), [])
        self.assertEqual(os.listdir(victim), [])
        self.assertTrue(os.path.islink(link))
        self.assertFalse(os.path.lexists(self.out("nowhere")))

    def test_missing_parent_not_created_and_path_not_echoed(self):
        ws = Workspace(self.tmp).write()
        target = os.path.join(self.tmp, "SECRETPARENT", "out")
        _, err = self.fail(ws.argv(target), 3, "output_parent_missing")
        self.assertNotIn("SECRETPARENT", err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "SECRETPARENT")))

    def test_invalid_output_shapes_and_repeat_target(self):
        ws = Workspace(self.tmp).write()
        for bad in ("", ".", "..", self.out("x") + "/"):
            self.fail(ws.argv(bad), 2, "output_invalid")
        self.ok(ws)
        self.fail(ws.argv(self.out()), 3, "output_exists")  # same target refused


class FilesystemFailureTests(Base):
    """Patches below are fakes used ONLY for failure injection."""

    def test_partial_os_write_is_completed(self):
        ws = Workspace(self.tmp).write()
        real_write = os.write

        def short_write(fd, data):
            return real_write(fd, bytes(data)[:3])

        with mock.patch.object(quote_bundle.os, "write", short_write):
            self.ok(ws)
        self.assertEqual(read_bytes(os.path.join(self.out(), "universe.json")), UNIVERSE_RAW)
        self.assertEqual(read_bytes(os.path.join(self.out(), "tpex.txt")), TPEX_TEXT.encode())

    def test_zero_length_write_fails_without_looping(self):
        ws = Workspace(self.tmp).write()
        with mock.patch.object(quote_bundle.os, "write", lambda fd, data: 0):
            self.fail(ws.argv(self.out()), 3, "output_failed", partial=True)

    def track_fds(self):
        opened, closed = [], []
        real_open, real_close = os.open, os.close

        def op(*a, **k):
            fd = real_open(*a, **k)
            opened.append(fd)
            return fd

        def cl(fd):
            closed.append(fd)
            return real_close(fd)

        return opened, closed, op, cl

    def test_failure_before_manifest_keeps_partial_output_and_closes_fds(self):
        ws = Workspace(self.tmp).write()
        opened, closed, op, cl = self.track_fds()
        with mock.patch.object(quote_bundle.os, "link", side_effect=OSError("boom")), \
                mock.patch.object(quote_bundle.os, "open", op), \
                mock.patch.object(quote_bundle.os, "close", cl):
            self.fail(ws.argv(self.out()), 3, "output_failed", partial=True)
        self.assertTrue(set(opened) <= set(closed))
        names = set(os.listdir(self.out()))
        self.assertIn(".manifest.pending", names)
        self.assertNotIn("manifest.json", names)
        self.assertIn("provenance.json", names)  # left for inspection, not deleted
        self.fail(ws.argv(self.out()), 3, "output_exists")

    def test_fsync_failure_closes_file_descriptors(self):
        ws = Workspace(self.tmp).write()
        opened, closed, op, cl = self.track_fds()
        with mock.patch.object(quote_bundle.os, "fsync", side_effect=OSError("boom")), \
                mock.patch.object(quote_bundle.os, "open", op), \
                mock.patch.object(quote_bundle.os, "close", cl):
            self.fail(ws.argv(self.out()), 3, "output_failed", partial=True)
        self.assertTrue(set(opened) <= set(closed))
        self.assertTrue(os.path.isdir(self.out()))  # not auto-deleted

    def test_failure_after_publication_flags_partial_and_keeps_manifest(self):
        ws = Workspace(self.tmp).write()
        with mock.patch.object(quote_bundle.os, "unlink", side_effect=OSError("boom")):
            self.fail(ws.argv(self.out()), 3, "output_failed", partial=True)
        names = set(os.listdir(self.out()))
        self.assertIn("manifest.json", names)  # complete manifest despite the error
        self.assertIn(".manifest.pending", names)

    def test_interrupt_after_reservation_is_130_and_partial(self):
        ws = Workspace(self.tmp).write()
        with mock.patch.object(quote_bundle.os, "link", side_effect=KeyboardInterrupt):
            self.fail(ws.argv(self.out()), 130, "interrupted", partial=True)

    def test_stdout_failure_after_creation_is_partial_true(self):
        ws = Workspace(self.tmp).write()

        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                pass

        err = io.StringIO()
        with contextlib.redirect_stdout(Broken()), contextlib.redirect_stderr(err):
            rc = quote_bundle.main(ws.argv(self.out()))
        self.assertEqual(rc, 4)
        doc = json.loads(err.getvalue())
        self.assertEqual((doc["stage"], doc["code"], doc["output_may_be_partial"]),
                         ("output", "output_failed", True))
        self.assertEqual(len(os.listdir(self.out())), 5)

    def test_unexpected_exception_is_redacted_before_and_after_reservation(self):
        ws = Workspace(self.tmp).write()
        with mock.patch.object(quote_bundle, "_canonical_json_bytes",
                               side_effect=RuntimeError("SECRETMSG /secret/path")):
            _, err = self.fail(ws.argv(self.out("a")), 4, "unexpected")
        self.assertNotIn("SECRETMSG", err)
        self.assertFalse(os.path.lexists(self.out("a")))
        with mock.patch.object(quote_bundle.os, "link", side_effect=RuntimeError("SECRETMSG")):
            _, err = self.fail(ws.argv(self.out("b")), 4, "unexpected", partial=True)
        self.assertNotIn("SECRETMSG", err)


class CliTests(Base):
    def test_help_exits_zero(self):
        code, out, err = run_main(["--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("build", out)

    def test_bad_arguments_are_usage_errors_without_echo(self):
        ws = Workspace(self.tmp).write()
        good = ws.argv(self.out())
        secret = "SECRETARG"
        bad = [
            [],
            ["frobnicate"],
            good + ["--unknown", secret],
            good + ["--request", secret],  # duplicate
            ["build", "--req", ws.request_path, "--expected-request-sha256", ws.request_sha,
             "--output", self.out()],  # abbreviation
            ["build", "--request=" + secret, "--expected-request-sha256", ws.request_sha,
             "--output", self.out()],
            good[:-2],
            good + [secret],
        ]
        for argv in bad:
            _, err = self.fail(argv, 2, "usage_error")
            self.assertNotIn(secret, err)
        self.assertFalse(os.path.lexists(self.out()))

    def test_error_json_never_contains_paths(self):
        ws = Workspace(self.tmp).write()
        _, err = self.fail(ws.argv(self.out(), "0" * 64), 2, "hash_mismatch")
        self.assertNotIn(self.tmp, err)
        self.assertEqual(json.loads(err)["command"], "build")


if __name__ == "__main__":
    unittest.main()
