"""Unit tests for revenue_observation.py (stdlib unittest, synthetic data only).

No network, no database.  The real pinned revenue_json.py next to this file is
used (never modified); pin tests use temporary copies.
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

import revenue_observation as ro

HERE = os.path.dirname(os.path.abspath(__file__))
PERIOD = "2026-11"
OBSERVED = "2026-12-01T01:02:03.456789Z"

KEYS14 = [
    "出表日期", "資料年月", "公司代號", "公司名稱", "產業別",
    "營業收入-當月營收", "營業收入-上月營收", "營業收入-去年當月營收",
    "營業收入-上月比較增減(%)", "營業收入-去年同月增減(%)",
    "累計營業收入-當月累計營收", "累計營業收入-去年累計營收",
    "累計營業收入-前期比較增減(%)", "備註",
]


def make_row(code="2330", revenue="100", period="11511", date="1151210"):
    row = {key: "1" for key in KEYS14}
    row["出表日期"] = date
    row["資料年月"] = period
    row["公司代號"] = code
    row["公司名稱"] = "測試公司"
    row["產業別"] = "半導體"
    row["營業收入-當月營收"] = revenue
    row["備註"] = "-"
    return row


def make_raw(rows=None):
    if rows is None:
        rows = [make_row("2330", "100"), make_row("1101", "-5"), make_row("2603", "0")]
    return json.dumps(rows, ensure_ascii=False).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ro-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.raw = make_raw()
        self.input = os.path.join(self.tmp, "input.bin")
        with open(self.input, "wb") as fh:
            fh.write(self.raw)
        self.counter = 0

    def new_out(self):
        self.counter += 1
        return os.path.join(self.tmp, "out%d" % self.counter)

    def build(self, out=None, **over):
        args = dict(input_path=self.input, expected_sha256=sha(self.raw), market="twse",
                    expected_period=PERIOD, observed_at=OBSERVED,
                    output_dir=out if out is not None else self.new_out())
        args.update(over)
        return ro.build_bundle(**args)

    def built(self, **over):
        out = self.new_out()
        result = self.build(out, **over)
        return out, result

    @staticmethod
    def read(path):
        with open(path, "rb") as fh:
            return fh.read()

    def manifest_hash(self, out):
        return sha(self.read(os.path.join(out, "manifest.json")))

    def audit(self, out, expected=None):
        path = os.path.join(out, "manifest.json")
        return ro.audit_bundle(path, expected if expected is not None else self.manifest_hash(out))

    def set_manifest(self, out, data):
        path = os.path.join(out, "manifest.json")
        with open(path, "wb") as fh:
            fh.write(data)
        return sha(data)

    def mutate_manifest(self, out, fn):
        doc = json.loads(self.read(os.path.join(out, "manifest.json")))
        fn(doc)
        return self.set_manifest(out, ro._canonical(doc))

    def assertFails(self, call, stage=None, code=None, exit_code=None):
        with self.assertRaises(ro.BundleFailure) as cm:
            call()
        if stage is not None:
            self.assertEqual(cm.exception.stage, stage)
        if code is not None:
            self.assertEqual(cm.exception.code, code)
        if exit_code is not None:
            self.assertEqual(cm.exception.exit_code, exit_code)
        return cm.exception

    def snapshot(self, root):
        snap = {}
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                path = os.path.join(dirpath, name)
                st = os.lstat(path)
                content = self.read(path) if stat.S_ISREG(st.st_mode) else None
                snap[path] = (st.st_mode, st.st_size, st.st_mtime_ns, content)
        return snap

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ro.main(argv)
        return code, out.getvalue(), err.getvalue()

    def build_argv(self, out=None, **over):
        values = {
            "--input": self.input, "--expected-sha256": sha(self.raw), "--market": "twse",
            "--expected-period": PERIOD, "--observed-at": OBSERVED,
            "--output": out if out is not None else self.new_out(),
        }
        values.update(over)
        argv = ["build"]
        for key, value in values.items():
            argv += [key, value]
        return argv


class BuildAuditTests(Base):
    def test_build_and_audit_both_markets(self):
        for market in ("twse", "tpex"):
            out, result = self.built(market=market)
            self.assertEqual(sorted(os.listdir(out)), ["manifest.json", "parsed.json", "raw.bin"])
            self.assertEqual(self.read(os.path.join(out, "raw.bin")), self.raw)
            manifest_bytes = self.read(os.path.join(out, "manifest.json"))
            manifest = json.loads(manifest_bytes)
            self.assertEqual(manifest["market"], market)
            self.assertEqual(manifest["semantic_evidence_ref"], None)
            self.assertEqual(set(manifest["claims"].values()), {False})
            self.assertEqual(len(manifest["claims"]), 5)
            self.assertEqual(manifest["parser_sha256"], ro.PARSER_SHA256)
            self.assertNotIn("bundle_id", manifest)
            self.assertTrue(manifest_bytes.endswith(b"}\n"))
            self.assertEqual(result["bundle_id"], sha(manifest_bytes))
            self.assertEqual(result["status"], "created")
            self.assertEqual(result["rows"], 3)
            self.assertTrue(result["output_reserved"] and result["manifest_may_exist"])
            audited = self.audit(out)
            self.assertEqual(audited["status"], "verified")
            self.assertEqual(audited["command"], "audit")
            self.assertEqual(audited["bundle_id"], result["bundle_id"])
            self.assertFalse(audited["output_reserved"])
            self.assertFalse(audited["manifest_may_exist"])
            self.assertEqual(audited["claims"], result["claims"])
            self.assertEqual(set(audited["claims"].values()), {False})
            self.assertEqual(audited["observation_basis"], "caller-asserted")

    def test_parsed_json_is_canonical_parser_output(self):
        out, _ = self.built()
        parsed_bytes = self.read(os.path.join(out, "parsed.json"))
        parsed = json.loads(parsed_bytes)
        self.assertEqual(ro._canonical(parsed), parsed_bytes)
        self.assertEqual(parsed["market"], "twse")
        self.assertEqual(parsed["input_sha256"], sha(self.raw))

    def test_negative_zero_and_large_exact_values(self):
        big = "9007199254740993"
        raw = make_raw([make_row("1000", "-5"), make_row("1001", "0"),
                        make_row("1002", big), make_row("1003", "-" + big)])
        self.raw = raw
        with open(self.input, "wb") as fh:
            fh.write(raw)
        out, _ = self.built()
        parsed = json.loads(self.read(os.path.join(out, "parsed.json")))
        amounts = [o["monthly_revenue_amount"] for o in parsed["observations"]]
        self.assertEqual(amounts, ["-5", "0", big, "-" + big])
        self.assertEqual(self.audit(out)["rows"], 4)

    def test_deterministic_new_directories(self):
        a, ra = self.built()
        b, rb = self.built()
        for name in ("raw.bin", "parsed.json", "manifest.json"):
            self.assertEqual(self.read(os.path.join(a, name)), self.read(os.path.join(b, name)))
        self.assertEqual(ra, rb)

    def test_different_observed_at_is_a_new_bundle_same_raw_and_parsed(self):
        a, ra = self.built()
        b, rb = self.built(observed_at="2026-12-02T00:00:00.000000Z")
        self.assertNotEqual(ra["bundle_id"], rb["bundle_id"])
        for name in ("raw.bin", "parsed.json"):
            self.assertEqual(self.read(os.path.join(a, name)), self.read(os.path.join(b, name)))
        self.assertEqual(self.audit(b)["observed_at"], "2026-12-02T00:00:00.000000Z")

    def test_input_unchanged(self):
        before = os.stat(self.input)
        content = self.read(self.input)
        self.built()
        after = os.stat(self.input)
        self.assertEqual((before.st_size, before.st_mtime_ns, before.st_mode),
                         (after.st_size, after.st_mtime_ns, after.st_mode))
        self.assertEqual(content, self.read(self.input))

    def test_source_replaced_after_read_uses_memory_bytes(self):
        real = ro._read_bounded
        calls = []

        def replacing(path, limit, stage):
            data = real(path, limit, stage)
            calls.append(path)
            if path == self.input:
                with open(self.input, "wb") as fh:
                    fh.write(b"replaced")
            return data

        out = self.new_out()
        with mock.patch.object(ro, "_read_bounded", replacing):
            self.build(out)
        self.assertEqual(self.read(os.path.join(out, "raw.bin")), self.raw)
        self.assertEqual(self.audit(out)["status"], "verified")

    def test_read_and_parse_counts(self):
        real_read, real_load = ro._read_bounded, ro._load_parser
        reads, loads, parses = [], [], []

        class Counting:
            def __init__(self, real):
                self.real = real
                self.ParserFailure = real.ParserFailure

            def parse_response(self, *args):
                parses.append(1)
                return self.real.parse_response(*args)

        def read(path, limit, stage):
            reads.append(os.path.basename(path))
            return real_read(path, limit, stage)

        def load():
            loads.append(1)
            return Counting(real_load())

        with mock.patch.object(ro, "_read_bounded", read), mock.patch.object(ro, "_load_parser", load):
            out = self.new_out()
            self.build(out)
            self.assertEqual(sorted(reads), ["input.bin", "revenue_json.py"])
            self.assertEqual((len(loads), len(parses)), (1, 1))
            reads.clear(), loads.clear(), parses.clear()
            self.audit(out)
            self.assertEqual(sorted(reads),
                             ["manifest.json", "parsed.json", "raw.bin", "revenue_json.py"])
            self.assertEqual((len(loads), len(parses)), (1, 1))

    def test_no_mkdir_before_reservation_point(self):
        cases = [
            dict(expected_sha256="0" * 64),            # hash mismatch
            dict(expected_period="2026-10"),           # parser rejects
            dict(market="nyse"),                       # argument
            dict(observed_at="2026-02-29T00:00:00.000000Z"),
            dict(input_path=os.path.join(self.tmp, "missing.bin")),
        ]
        for over in cases:
            out = self.new_out()
            with mock.patch.object(ro.os, "mkdir", side_effect=AssertionError("mkdir")):
                exc = self.assertFails(lambda: self.build(out, **over))
            self.assertFalse(os.path.lexists(out))
            self.assertFalse(exc.output_reserved)
            self.assertFalse(exc.manifest_may_exist)

    def test_error_codes_for_build(self):
        self.assertFails(lambda: self.build(expected_sha256="f" * 64), "hash", "hash_mismatch", 2)
        self.assertFails(lambda: self.build(expected_period="2026-10"), "parse", "parse_rejected", 2)
        missing = os.path.join(self.tmp, "nope")
        self.assertFails(lambda: self.build(input_path=missing), "input", "file_unreadable", 2)
        self.assertFails(lambda: self.build(input_path=self.tmp), "input", "file_not_regular", 2)

    def test_wrong_period_month_rejected_by_parser(self):
        self.assertFails(lambda: self.build(expected_period="2026-12"), "parse", "parse_rejected")


class ArgumentTests(Base):
    def test_observed_at_validation(self):
        valid = [
            "2024-02-29T23:59:59.999999Z", "2000-02-29T00:00:00.000000Z",
            "0001-01-01T00:00:00.000000Z", "9999-12-31T23:59:59.999999Z",
            "2026-04-30T00:00:00.000000Z", "2026-01-01T00:00:00.000000Z",
        ]
        invalid = [
            "2023-02-29T00:00:00.000000Z", "1900-02-29T00:00:00.000000Z",
            "2100-02-29T00:00:00.000000Z", "0000-01-01T00:00:00.000000Z",
            "2026-04-31T00:00:00.000000Z", "2026-00-10T00:00:00.000000Z",
            "2026-13-10T00:00:00.000000Z", "2026-01-00T00:00:00.000000Z",
            "2026-01-01T24:00:00.000000Z", "2026-01-01T23:60:00.000000Z",
            "2026-01-01T23:59:60.000000Z", "2026-1-01T00:00:00.000000Z",
            "2026-01-01T00:00:00.000000+00:00", "2026-01-01T00:00:00.000000z",
            "2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000Z",
            "2026-01-01 00:00:00.000000Z", " 2026-01-01T00:00:00.000000Z",
            "2026-01-01T00:00:00.000000Z ", "2026-01-01T00:00:00.000000Z\n",
            "２０２６-01-01T00:00:00.000000Z", "", None, 5, b"2026-01-01T00:00:00.000000Z",
        ]
        for value in valid:
            self.assertTrue(ro._valid_observed_at(value), value)
        for value in invalid:
            self.assertFalse(ro._valid_observed_at(value), repr(value))

    def test_leap_day_build_end_to_end(self):
        out, result = self.built(observed_at="2024-02-29T23:59:59.999999Z")
        self.assertEqual(result["observed_at"], "2024-02-29T23:59:59.999999Z")
        self.assertEqual(self.audit(out)["observed_at"], "2024-02-29T23:59:59.999999Z")

    def test_period_validation(self):
        for good in ("0001-01", "2026-11", "9999-12"):
            self.assertTrue(ro._valid_period(good))
        for bad in ("0000-01", "2026-00", "2026-13", "2026-1", "202611", "2026-11 ",
                    "２０２６-11", "", None, 202611):
            self.assertFalse(ro._valid_period(bad), repr(bad))

    def test_invalid_arguments_rejected_without_io(self):
        good = dict(input_path=self.input, expected_sha256=sha(self.raw), market="twse",
                    expected_period=PERIOD, observed_at=OBSERVED)
        bad_values = [
            ("expected_sha256", sha(self.raw).upper()), ("expected_sha256", "ab"),
            ("expected_sha256", None), ("expected_sha256", sha(self.raw).encode()),
            ("market", "TWSE"), ("market", "otc"), ("market", None),
            ("expected_period", "2026-13"), ("observed_at", "2026-01-01"),
            ("input_path", ""), ("input_path", "a\x00b"), ("input_path", b"x"),
            ("input_path", None),
        ]
        for key, value in bad_values:
            args = dict(good, output_dir=self.new_out())
            args[key] = value
            with mock.patch.object(ro, "_read_bounded", side_effect=AssertionError("read")), \
                    mock.patch.object(ro, "_load_parser", side_effect=AssertionError("load")):
                self.assertFails(lambda: ro.build_bundle(**args), "arguments", "invalid_argument", 2)
            self.assertFalse(os.path.lexists(args["output_dir"]))
        for out in ("", "a\x00b", None, b"out", 5):
            args = dict(good, output_dir=out)
            self.assertFails(lambda: ro.build_bundle(**args), "arguments", "invalid_argument")

    def test_audit_arguments(self):
        out, _ = self.built()
        h = self.manifest_hash(out)
        for path in ("", "a\x00manifest.json", os.path.join(out, "other.json"), None, b"x",
                     os.path.join(out, "manifest.json") + os.sep):
            self.assertFails(lambda: ro.audit_bundle(path, h), "arguments", "invalid_argument")
        for value in (h.upper(), h[:-1], None, 1):
            self.assertFails(lambda: ro.audit_bundle(os.path.join(out, "manifest.json"), value),
                             "arguments", "invalid_argument")


class PinTests(Base):
    def make_pin_dir(self, mutate=None):
        pin_dir = os.path.join(self.tmp, "pin")
        os.mkdir(pin_dir)
        data = self.read(os.path.join(HERE, "revenue_json.py"))
        if mutate is not None:
            data = mutate(data)
        if data is not None:
            with open(os.path.join(pin_dir, "revenue_json.py"), "wb") as fh:
                fh.write(data)
        return pin_dir

    def test_real_parser_matches_pin(self):
        self.assertEqual(sha(self.read(os.path.join(HERE, "revenue_json.py"))), ro.PARSER_SHA256)

    def test_loaded_module_is_fresh_with_file_set(self):
        a, b = ro._load_parser(), ro._load_parser()
        self.assertIsNot(a, b)
        self.assertNotEqual(a.__name__, "__main__")
        self.assertEqual(a.__file__, os.path.join(ro._PIN_DIR, "revenue_json.py"))

    def test_identical_copy_in_other_dir_loads(self):
        pin_dir = self.make_pin_dir()
        with mock.patch.object(ro, "_PIN_DIR", pin_dir):
            module = ro._load_parser()
        self.assertEqual(module.__file__, os.path.join(pin_dir, "revenue_json.py"))

    def test_modified_pin_rejected_without_side_effects(self):
        out, _ = self.built()
        h = self.manifest_hash(out)
        before = self.snapshot(self.tmp)
        pin_dir = self.make_pin_dir(lambda d: d + b"\n# changed\n")
        before = self.snapshot(self.tmp)
        new_out = self.new_out()
        with mock.patch.object(ro, "_PIN_DIR", pin_dir):
            self.assertFails(lambda: self.build(new_out), "dependencies",
                             "dependency_hash_mismatch", 2)
            self.assertFails(lambda: ro.audit_bundle(os.path.join(out, "manifest.json"), h),
                             "dependencies", "dependency_hash_mismatch", 2)
        self.assertFalse(os.path.lexists(new_out))
        self.assertEqual(before, self.snapshot(self.tmp))

    def test_missing_oversized_symlink_pin_rejected(self):
        with mock.patch.object(ro, "_PIN_DIR", self.make_pin_dir(lambda d: None)):
            self.assertFails(lambda: self.build(), "dependencies", "file_unreadable")
        shutil.rmtree(os.path.join(self.tmp, "pin"))
        with mock.patch.object(ro, "_PIN_DIR", self.make_pin_dir(lambda d: b"x" * (256 * 1024 + 1))):
            self.assertFails(lambda: self.build(), "dependencies", "file_too_large")
        shutil.rmtree(os.path.join(self.tmp, "pin"))
        pin_dir = self.make_pin_dir(lambda d: None)
        os.symlink(os.path.join(HERE, "revenue_json.py"), os.path.join(pin_dir, "revenue_json.py"))
        with mock.patch.object(ro, "_PIN_DIR", pin_dir):
            self.assertFails(lambda: self.build(), "dependencies", "file_unreadable")

    def test_pin_checked_every_call_no_cache(self):
        out = self.new_out()
        self.build(out)
        pin_dir = self.make_pin_dir()
        with mock.patch.object(ro, "_PIN_DIR", pin_dir):
            self.build()
            with open(os.path.join(pin_dir, "revenue_json.py"), "ab") as fh:
                fh.write(b"\n#x\n")
            self.assertFails(lambda: self.build(), "dependencies", "dependency_hash_mismatch")


class AuditRejectionTests(Base):
    def setUp(self):
        super().setUp()
        self.out, self.result = self.built()

    def test_wrong_expected_hash_fails_before_decode(self):
        self.set_manifest(self.out, b"{not json")
        self.assertFails(lambda: ro.audit_bundle(os.path.join(self.out, "manifest.json"), "0" * 64),
                         "manifest", "hash_mismatch", 2)
        self.assertFails(lambda: self.audit(self.out, "1" * 64), "manifest", "hash_mismatch")

    def test_one_byte_tamper_of_each_member(self):
        h = self.manifest_hash(self.out)
        for name in ("raw.bin", "parsed.json", "manifest.json"):
            path = os.path.join(self.out, name)
            original = self.read(path)
            tampered = bytearray(original)
            tampered[len(tampered) // 2] ^= 0x01
            with open(path, "wb") as fh:
                fh.write(bytes(tampered))
            self.assertFails(lambda: self.audit(self.out, h))
            with open(path, "wb") as fh:
                fh.write(original)
        self.assertEqual(self.audit(self.out, h)["status"], "verified")

    def test_raw_and_parsed_tamper_codes(self):
        h = self.manifest_hash(self.out)
        raw_path = os.path.join(self.out, "raw.bin")
        with open(raw_path, "ab") as fh:
            fh.write(b" ")
        self.assertFails(lambda: self.audit(self.out, h), "bundle", "raw_mismatch")
        with open(raw_path, "wb") as fh:
            fh.write(self.raw)
        with open(os.path.join(self.out, "parsed.json"), "ab") as fh:
            fh.write(b" ")
        self.assertFails(lambda: self.audit(self.out, h), "bundle", "parsed_mismatch")

    def test_parsed_forged_with_updated_hash_rejected(self):
        path = os.path.join(self.out, "parsed.json")
        parsed = json.loads(self.read(path))
        parsed["claims"]["database_applied"] = True
        forged = ro._canonical(parsed)
        with open(path, "wb") as fh:
            fh.write(forged)

        def fix(doc):
            doc["parsed"]["sha256"] = sha(forged)
            doc["parsed"]["bytes"] = len(forged)

        new_hash = self.mutate_manifest(self.out, fix)
        self.assertFails(lambda: self.audit(self.out, new_hash), "bundle", "parsed_mismatch")

    def test_wrong_period_in_manifest_rejected(self):
        new_hash = self.mutate_manifest(self.out, lambda d: d.__setitem__("expected_period", "2026-10"))
        self.assertFails(lambda: self.audit(self.out, new_hash), "parse", "parse_rejected")

    def test_wrong_market_value_still_must_regenerate_equal(self):
        new_hash = self.mutate_manifest(self.out, lambda d: d.__setitem__("market", "tpex"))
        self.assertFails(lambda: self.audit(self.out, new_hash), "bundle", "parsed_mismatch")

    def test_changed_observed_at_with_new_hash_is_valid_new_bundle(self):
        new_hash = self.mutate_manifest(
            self.out, lambda d: d.__setitem__("observed_at", "2027-01-01T00:00:00.000000Z"))
        self.assertEqual(self.audit(self.out, new_hash)["observed_at"], "2027-01-01T00:00:00.000000Z")

    def test_manifest_schema_variants(self):
        def set_key(key, value):
            return lambda d: d.__setitem__(key, value)

        def set_nested(key, sub, value):
            return lambda d: d[key].__setitem__(sub, value)

        def drop(key):
            return lambda d: d.pop(key)

        mutations = [
            set_key("schema", "x"), set_key("mode", "x"), set_key("market", "nyse"),
            set_key("market", None), set_key("expected_period", "2026-13"),
            set_key("observed_at", "2026-02-30T00:00:00.000000Z"),
            set_key("observation_basis", "verified"), set_key("parser_sha256", "0" * 64),
            set_key("parser_profile", "x"), set_key("semantic_evidence_ref", "ref"),
            set_key("semantic_evidence_ref", {}), set_key("extra", 1), drop("claims"),
            drop("raw"), set_key("claims", {}), set_key("claims", None),
            set_nested("claims", "database_applied", True),
            set_nested("claims", "source_authenticity_verified", True),
            set_nested("claims", "observed_at_verified", 0),
            set_nested("claims", "unknown", False),
            set_nested("raw", "path", "../raw.bin"), set_nested("raw", "path", "other.bin"),
            set_nested("raw", "sha256", "A" * 64), set_nested("raw", "bytes", True),
            set_nested("raw", "bytes", 0), set_nested("raw", "bytes", -1),
            set_nested("raw", "bytes", ro.RAW_MAX_BYTES + 1),
            set_nested("raw", "extra", 1), set_nested("parsed", "path", "x.json"),
            set_nested("parsed", "bytes", True), set_nested("parsed", "bytes", 0),
            set_nested("parsed", "bytes", ro.PARSED_MAX_BYTES + 1),
            set_nested("parsed", "bytes", "5"), drop("semantic_evidence_ref"),
        ]
        original = self.read(os.path.join(self.out, "manifest.json"))
        for fn in mutations:
            self.set_manifest(self.out, original)
            new_hash = self.mutate_manifest(self.out, fn)
            self.assertFails(lambda: self.audit(self.out, new_hash), "manifest", "schema_invalid", 2)

    def test_manifest_encoding_and_json_variants(self):
        original = self.read(os.path.join(self.out, "manifest.json"))
        text = original.decode("utf-8")
        size = json.loads(text)["raw"]["bytes"]
        doc = json.loads(text)
        reversed_top = dict(reversed(list(doc.items())))
        reversed_text = json.dumps(reversed_top, separators=(",", ":")) + "\n"
        self.assertNotEqual(reversed_text.encode("utf-8"), original)
        cases = {
            "bom_present": b"\xef\xbb\xbf" + original,
            "utf8_invalid": original[:-1] + b"\xff\n",
            "json_invalid": [
                text[:1] + '"market":"twse",' + text[1:],                      # duplicate key
                text.replace('"bytes":%d' % size, '"bytes":%d.0' % size, 1),    # float
                text.replace('"bytes":%d' % size, '"bytes":1e3', 1),
                text.replace('"bytes":%d' % size, '"bytes":NaN', 1),
                text.replace('"bytes":%d' % size, '"bytes":' + "9" * 5000, 1),  # huge int
                text.strip() + " x",
                "",
            ],
            "not_canonical": [
                text.rstrip("\n"), text + "\n", text.replace("\n", "\r\n"),
                json.dumps(json.loads(text), indent=1) + "\n",
                json.dumps(json.loads(text), sort_keys=True) + "\n",
                reversed_text,                                                  # unsorted keys
                text.replace('"twse"', '"\\u0074wse"') if '"twse"' in text else text + " ",
            ],
        }
        for code, variants in cases.items():
            if not isinstance(variants, list):
                variants = [variants]
            for index, variant in enumerate(variants):
                data = variant if isinstance(variant, bytes) else variant.encode("utf-8")
                if not data:
                    continue
                with self.subTest(variant="%s#%d" % (code, index)):
                    new_hash = self.set_manifest(self.out, data)
                    exc = self.assertFails(lambda: self.audit(self.out, new_hash), "manifest")
                    self.assertEqual(exc.exit_code, 2)
                    if code != "not_canonical" or exc.code != "schema_invalid":
                        self.assertEqual(exc.code, code, data[:60])
        self.set_manifest(self.out, b"")
        self.assertFails(lambda: self.audit(self.out, sha(b"")), "manifest", "file_empty")

    def test_manifest_deeply_nested_empty_arrays_rejected(self):
        # Python 3.11 json.loads raises RecursionError -> json_invalid; 3.13 parses it and
        # the root-structure check yields schema_invalid.  Either is a rejection.
        data = ("[" * 5000 + "]" * 5000).encode("utf-8")
        new_hash = self.set_manifest(self.out, data)
        before = self.snapshot(self.out)
        exc = self.assertFails(lambda: self.audit(self.out, new_hash), "manifest")
        self.assertIn(exc.code, {"json_invalid", "schema_invalid"})
        self.assertEqual(exc.exit_code, 2)
        self.assertIs(exc.output_reserved, False)
        self.assertIs(exc.manifest_may_exist, False)
        self.assertEqual(before, self.snapshot(self.out))

    def test_manifest_too_large(self):
        data = self.read(os.path.join(self.out, "manifest.json")) + b" " * ro.MANIFEST_MAX_BYTES
        new_hash = self.set_manifest(self.out, data)
        self.assertFails(lambda: self.audit(self.out, new_hash), "manifest", "file_too_large")

    def test_manifest_symlink_rejected(self):
        original = self.read(os.path.join(self.out, "manifest.json"))
        h = sha(original)
        other = os.path.join(self.tmp, "other.json")
        with open(other, "wb") as fh:
            fh.write(original)
        os.unlink(os.path.join(self.out, "manifest.json"))
        os.symlink(other, os.path.join(self.out, "manifest.json"))
        self.assertFails(lambda: self.audit(self.out, h), "manifest", "file_unreadable")

    def test_directory_entries_must_be_exact(self):
        h = self.manifest_hash(self.out)
        for extra in ("manifest.pending", "extra.txt", "sub"):
            path = os.path.join(self.out, extra)
            if extra == "sub":
                os.mkdir(path)
            else:
                with open(path, "wb") as fh:
                    fh.write(b"x")
            self.assertFails(lambda: self.audit(self.out, h), "bundle", "bundle_entries_invalid", 2)
            if extra == "sub":
                os.rmdir(path)
            else:
                os.unlink(path)
        self.assertEqual(self.audit(self.out, h)["status"], "verified")

    def test_missing_member(self):
        h = self.manifest_hash(self.out)
        os.unlink(os.path.join(self.out, "parsed.json"))
        self.assertFails(lambda: self.audit(self.out, h), "bundle", "bundle_entries_invalid")

    def test_symlink_and_fifo_members_rejected(self):
        h = self.manifest_hash(self.out)
        raw_path = os.path.join(self.out, "raw.bin")
        os.unlink(raw_path)
        elsewhere = os.path.join(self.tmp, "elsewhere.bin")
        with open(elsewhere, "wb") as fh:
            fh.write(self.raw)
        os.symlink(elsewhere, raw_path)
        self.assertFails(lambda: self.audit(self.out, h), "bundle", "file_unreadable")
        os.unlink(raw_path)
        os.mkfifo(raw_path)
        self.assertFails(lambda: self.audit(self.out, h), "bundle", "file_not_regular")

    def test_audit_never_writes(self):
        before = self.snapshot(self.out)
        self.audit(self.out)
        self.assertEqual(before, self.snapshot(self.out))
        self.assertFails(lambda: self.audit(self.out, "2" * 64))
        self.assertEqual(before, self.snapshot(self.out))

    def test_audit_failure_flags_false(self):
        exc = self.assertFails(lambda: self.audit(self.out, "2" * 64))
        self.assertFalse(exc.output_reserved)
        self.assertFalse(exc.manifest_may_exist)

    def test_manifest_in_other_dir_is_used_with_same_dir_members(self):
        # Members are always taken from the manifest's own directory.
        other = self.new_out()
        shutil.copytree(self.out, other)
        self.assertEqual(self.audit(other)["status"], "verified")


class OutputTests(Base):
    def test_existing_targets_rejected_unchanged(self):
        empty = os.path.join(self.tmp, "empty")
        os.mkdir(empty)
        exc = self.assertFails(lambda: self.build(empty), "output", "output_exists", 4)
        self.assertFalse(exc.output_reserved)
        self.assertEqual(os.listdir(empty), [])

        same, _ = self.built()
        before = self.snapshot(same)
        self.assertFails(lambda: self.build(same), "output", "output_exists")
        self.assertEqual(before, self.snapshot(same))

        link = os.path.join(self.tmp, "link")
        target = os.path.join(self.tmp, "target")
        os.mkdir(target)
        os.symlink(target, link)
        self.assertFails(lambda: self.build(link), "output", "output_exists")
        self.assertEqual(os.listdir(target), [])
        dangling = os.path.join(self.tmp, "dangling")
        os.symlink(os.path.join(self.tmp, "nowhere"), dangling)
        self.assertFails(lambda: self.build(dangling), "output", "output_exists")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nowhere")))

        file_path = os.path.join(self.tmp, "afile")
        with open(file_path, "wb") as fh:
            fh.write(b"keep")
        self.assertFails(lambda: self.build(file_path), "output", "output_exists")
        self.assertEqual(self.read(file_path), b"keep")

    def test_parent_must_exist_and_is_not_created(self):
        out = os.path.join(self.tmp, "no", "such", "out")
        exc = self.assertFails(lambda: self.build(out), "output", "output_parent_missing", 4)
        self.assertFalse(exc.output_reserved)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "no")))

    def test_directory_mode_and_file_modes(self):
        out, _ = self.built()
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode) & 0o077, 0)
        for name in os.listdir(out):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(out, name)).st_mode) & 0o077, 0)

    def test_write_returning_zero(self):
        out = self.new_out()
        with mock.patch.object(ro.os, "write", return_value=0):
            exc = self.assertFails(lambda: self.build(out), "output", "output_failed", 4)
        self.assertTrue(exc.output_reserved)
        self.assertFalse(exc.manifest_may_exist)
        self.assertEqual(os.listdir(out), ["raw.bin"])

    def test_short_writes_complete(self):
        real = os.write

        def one_byte(fd, data):
            return real(fd, bytes(data[:1]))

        out = self.new_out()
        with mock.patch.object(ro.os, "write", one_byte):
            self.build(out)
        reference, _ = self.built()
        for name in ("raw.bin", "parsed.json", "manifest.json"):
            self.assertEqual(self.read(os.path.join(out, name)),
                             self.read(os.path.join(reference, name)))

    def fsync_failing_at(self, n):
        real = os.fsync
        count = []

        def fsync(fd):
            count.append(1)
            if len(count) == n:
                raise OSError("injected")
            return real(fd)

        return fsync

    def test_fsync_failures_keep_partial_files_and_flags(self):
        expectations = {
            1: (["raw.bin"], True, False),
            2: (["parsed.json", "raw.bin"], True, False),
            3: (["manifest.pending", "parsed.json", "raw.bin"], True, False),
        }
        for n, (names, reserved, manifest_flag) in expectations.items():
            out = self.new_out()
            with mock.patch.object(ro.os, "fsync", self.fsync_failing_at(n)):
                exc = self.assertFails(lambda: self.build(out), "output", "output_failed", 4)
            self.assertEqual(sorted(os.listdir(out)), names)
            self.assertEqual((exc.output_reserved, exc.manifest_may_exist),
                             (reserved, manifest_flag))

    def test_directory_fsync_failure_manifest_visible(self):
        out = self.new_out()
        with mock.patch.object(ro.os, "fsync", self.fsync_failing_at(4)):
            exc = self.assertFails(lambda: self.build(out), "output", "output_failed", 4)
        self.assertTrue(exc.output_reserved and exc.manifest_may_exist)
        self.assertEqual(sorted(os.listdir(out)), ["manifest.json", "parsed.json", "raw.bin"])
        self.assertEqual(self.audit(out)["status"], "verified")

    def test_link_failure(self):
        out = self.new_out()
        with mock.patch.object(ro.os, "link", side_effect=OSError("injected")):
            exc = self.assertFails(lambda: self.build(out), "output", "output_failed", 4)
        self.assertTrue(exc.output_reserved and exc.manifest_may_exist)
        self.assertEqual(sorted(os.listdir(out)), ["manifest.pending", "parsed.json", "raw.bin"])

    def test_unlink_failure(self):
        out = self.new_out()
        with mock.patch.object(ro.os, "unlink", side_effect=OSError("injected")):
            exc = self.assertFails(lambda: self.build(out), "output", "output_failed", 4)
        self.assertTrue(exc.output_reserved and exc.manifest_may_exist)
        self.assertEqual(sorted(os.listdir(out)),
                         ["manifest.json", "manifest.pending", "parsed.json", "raw.bin"])

    def test_mkdir_failure_not_reserved(self):
        out = self.new_out()
        with mock.patch.object(ro.os, "mkdir", side_effect=PermissionError("injected")):
            exc = self.assertFails(lambda: self.build(out), "output", "output_failed", 4)
        self.assertFalse(exc.output_reserved or exc.manifest_may_exist)

    def test_keyboard_interrupt_keeps_flags(self):
        out = self.new_out()
        with mock.patch.object(ro.os, "link", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt) as cm:
                self.build(out)
        self.assertTrue(cm.exception.output_reserved)
        self.assertTrue(cm.exception.manifest_may_exist)
        out2 = self.new_out()
        with mock.patch.object(ro.os, "write", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt) as cm:
                self.build(out2)
        self.assertTrue(cm.exception.output_reserved)
        self.assertFalse(cm.exception.manifest_may_exist)

    def test_oversized_parsed_rejected_before_mkdir(self):
        with mock.patch.object(ro, "PARSED_MAX_BYTES", 10), \
                mock.patch.object(ro.os, "mkdir", side_effect=AssertionError("mkdir")):
            out = self.new_out()
            self.assertFails(lambda: self.build(out), "prepare", "parsed_too_large", 2)
        self.assertFalse(os.path.lexists(out))

    def test_input_limits(self):
        big = os.path.join(self.tmp, "big.bin")
        with open(big, "wb") as fh:
            fh.write(b"x" * (ro.RAW_MAX_BYTES + 1))
        self.assertFails(lambda: self.build(input_path=big), "input", "file_too_large")
        empty = os.path.join(self.tmp, "empty.bin")
        open(empty, "wb").close()
        self.assertFails(lambda: self.build(input_path=empty), "input", "file_empty")
        link = os.path.join(self.tmp, "in-link")
        os.symlink(self.input, link)
        self.assertFails(lambda: self.build(input_path=link), "input", "file_unreadable")


class CliTests(Base):
    ERROR_KEYS = {"schema", "command", "status", "stage", "code", "output_reserved",
                  "manifest_may_exist"}
    RESULT_KEYS = {"schema", "command", "status", "bundle_id", "raw_sha256", "parsed_sha256",
                   "market", "expected_period", "observed_at", "observation_basis", "rows",
                   "claims", "output_reserved", "manifest_may_exist"}

    def test_help_reads_nothing(self):
        with mock.patch.object(ro, "_read_bounded", side_effect=AssertionError("read")), \
                mock.patch.object(ro, "_load_parser", side_effect=AssertionError("load")):
            code, out, err = self.run_main(["--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("revenue_observation.py", out)

    def test_cli_build_and_audit_success(self):
        out_dir = self.new_out()
        code, out, err = self.run_main(self.build_argv(out_dir))
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.endswith("\n") and out.count("\n") == 1)
        result = json.loads(out)
        self.assertEqual(set(result), self.RESULT_KEYS)
        self.assertEqual(result["schema"], "revenue-observation-result/1")
        self.assertEqual((result["command"], result["status"]), ("build", "created"))
        self.assertEqual(result["claims"], {k: False for k in ro._CLAIM_KEYS})
        self.assertTrue(result["output_reserved"] and result["manifest_may_exist"])
        self.assertNotIn(out_dir, out)
        self.assertNotIn("測試公司", out)
        code, out, err = self.run_main(
            ["audit", "--manifest", os.path.join(out_dir, "manifest.json"),
             "--expected-manifest-sha256", result["bundle_id"]])
        self.assertEqual((code, err), (0, ""))
        audited = json.loads(out)
        self.assertEqual(set(audited), self.RESULT_KEYS)
        self.assertEqual((audited["command"], audited["status"]), ("audit", "verified"))
        self.assertEqual((audited["output_reserved"], audited["manifest_may_exist"]), (False, False))

    def test_strict_options(self):
        good = self.build_argv()
        bad = [
            [],
            ["build"],
            ["bogus"],
            ["--help", "x"],
            ["-h"],
            ["build", "--help"],
            good + ["--output", self.new_out()],                       # extra
            good[:-2],                                                 # missing
            [a.replace("--market", "--market=twse") if a == "--market" else a for a in good],
            ["--mark" if a == "--market" else a for a in good],        # abbreviation
            ["--unknown" if a == "--output" else a for a in good],
            ["--input" if a == "--market" else a for a in good],       # duplicate
            ["audit", "--manifest", "x"],
            ["audit", "--manifest", "x", "--expected-manifest-sha256", "0" * 64, "--manifest", "y"],
            ["audit", "--manifest=x", "--expected-manifest-sha256", "0" * 64],
        ]
        for argv in bad:
            code, out, err = self.run_main(argv)
            self.assertEqual((code, out), (2, ""), argv)
            body = json.loads(err)
            self.assertEqual(set(body), self.ERROR_KEYS)
            self.assertEqual((body["stage"], body["code"]), ("arguments", "invalid_argument"))
            self.assertEqual((body["output_reserved"], body["manifest_may_exist"]), (False, False))

    def test_error_command_labels(self):
        code, _, err = self.run_main(["bogus"])
        self.assertIsNone(json.loads(err)["command"])
        code, _, err = self.run_main(["audit"])
        self.assertEqual(json.loads(err)["command"], "audit")
        code, _, err = self.run_main(self.build_argv()[:3])
        self.assertEqual(json.loads(err)["command"], "build")

    def test_non_string_argv_rejected_with_null_command(self):
        for argv in ("build", 5, [b"build"], ["build", 1], [None], {"build": 1}):
            code, out, err = self.run_main(argv)
            self.assertEqual((code, out), (2, ""), argv)
            body = json.loads(err)
            self.assertIsNone(body["command"])
            self.assertEqual(body["code"], "invalid_argument")

    def test_errors_do_not_echo_input(self):
        secret = os.path.join(self.tmp, "SECRET_PATH_xyz")
        argv = self.build_argv()
        argv[argv.index("--input") + 1] = secret
        code, out, err = self.run_main(argv)
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn("SECRET", err)
        self.assertNotIn(self.tmp, err)
        body = json.loads(err)
        self.assertEqual((body["stage"], body["code"]), ("input", "file_unreadable"))
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_exit_codes(self):
        code, _, err = self.run_main(self.build_argv(**{"--expected-sha256": "0" * 64}))
        self.assertEqual((code, json.loads(err)["code"]), (2, "hash_mismatch"))
        code, _, err = self.run_main(self.build_argv(**{"--expected-period": "2026-10"}))
        self.assertEqual((code, json.loads(err)["code"]), (2, "parse_rejected"))
        existing = os.path.join(self.tmp, "exists")
        os.mkdir(existing)
        code, _, err = self.run_main(self.build_argv(existing))
        self.assertEqual((code, json.loads(err)["code"]), (4, "output_exists"))

    def test_unexpected_and_unknown_labels_sanitised(self):
        with mock.patch.object(ro, "_build", side_effect=RuntimeError("SECRET detail /etc/x")):
            code, out, err = self.run_main(self.build_argv())
        self.assertEqual((code, out), (4, ""))
        body = json.loads(err)
        self.assertEqual((body["stage"], body["code"]), ("internal", "unexpected"))
        self.assertNotIn("SECRET", err)
        with mock.patch.object(ro, "_build", side_effect=ro.BundleFailure("SECRET stage", "SECRET code")):
            code, _, err = self.run_main(self.build_argv())
        body = json.loads(err)
        self.assertEqual((code, body["stage"], body["code"]), (4, "internal", "unexpected"))
        self.assertNotIn("SECRET", err)
        with mock.patch.object(ro, "_audit", side_effect=ValueError("SECRET")):
            code, _, err = self.run_main(["audit", "--manifest", "/x/manifest.json",
                                          "--expected-manifest-sha256", "0" * 64])
        self.assertEqual((code, json.loads(err)["code"]), (4, "unexpected"))

    def test_keyboard_interrupt_exit_130_with_flags(self):
        out_dir = self.new_out()
        with mock.patch.object(ro.os, "link", side_effect=KeyboardInterrupt()):
            code, out, err = self.run_main(self.build_argv(out_dir))
        body = json.loads(err)
        self.assertEqual((code, out), (130, ""))
        self.assertEqual(body["code"], "interrupted")
        self.assertTrue(body["output_reserved"] and body["manifest_may_exist"])
        with mock.patch.object(ro, "_audit", side_effect=KeyboardInterrupt()):
            code, _, err = self.run_main(["audit", "--manifest", "/x/manifest.json",
                                          "--expected-manifest-sha256", "0" * 64])
        body = json.loads(err)
        self.assertEqual(code, 130)
        self.assertFalse(body["output_reserved"] or body["manifest_may_exist"])

    def test_output_failure_flags_in_cli(self):
        # n=3: manifest.pending fsync, link not yet attempted; n=4: directory fsync.
        for n, expected in ((3, (True, False)), (4, (True, True))):
            out_dir = self.new_out()
            with mock.patch.object(ro.os, "fsync", self.fsync_failing_at(n)):
                code, out, err = self.run_main(self.build_argv(out_dir))
            body = json.loads(err)
            self.assertEqual((code, out, body["code"]), (4, "", "output_failed"))
            self.assertEqual((body["output_reserved"], body["manifest_may_exist"]), expected)

    def test_help_output_failure_reports_error_json(self):
        class BrokenWrite:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                pass

        class BrokenFlush:
            def write(self, _):
                return 0

            def flush(self):
                raise ValueError("closed")

        for stream in (BrokenWrite(), BrokenFlush()):
            err = io.StringIO()
            with mock.patch.object(sys, "stdout", stream), contextlib.redirect_stderr(err):
                code = ro.main(["--help"])
            body = json.loads(err.getvalue())
            self.assertEqual(code, 4)
            self.assertEqual(set(body), self.ERROR_KEYS)
            self.assertEqual((body["command"], body["stage"], body["code"]),
                             (None, "output", "output_failed"))
            self.assertEqual((body["output_reserved"], body["manifest_may_exist"]), (False, False))

    def test_tampered_exit_code_is_not_trusted(self):
        for bad_exit in (130, 4, 0, 2.0, "2", True, None):
            exc = ro.BundleFailure("hash", "hash_mismatch")
            exc.exit_code = bad_exit
            with mock.patch.object(ro, "_build", side_effect=exc):
                code, out, err = self.run_main(self.build_argv())
            body = json.loads(err)
            self.assertEqual((code, out), (4, ""), repr(bad_exit))
            self.assertEqual((body["stage"], body["code"]), ("internal", "unexpected"))
        exc = ro.BundleFailure("output", "output_failed")
        exc.exit_code = 4.0
        with mock.patch.object(ro, "_build", side_effect=exc):
            code, _, err = self.run_main(self.build_argv())
        self.assertEqual((code, json.loads(err)["code"]), (4, "unexpected"))
        exc = ro.BundleFailure("hash", "hash_mismatch")  # untampered stays accepted
        with mock.patch.object(ro, "_build", side_effect=exc):
            code, _, err = self.run_main(self.build_argv())
        self.assertEqual((code, json.loads(err)["code"]), (2, "hash_mismatch"))

    def fsync_failing_at(self, n):
        real = os.fsync
        count = []

        def fsync(fd):
            count.append(1)
            if len(count) == n:
                raise OSError("injected")
            return real(fd)

        return fsync

    def test_stdout_failure_keeps_flags_and_bundle(self):
        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                raise OSError("closed")

        out_dir = self.new_out()
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", Broken()), contextlib.redirect_stderr(err):
            code = ro.main(self.build_argv(out_dir))
        body = json.loads(err.getvalue())
        self.assertEqual((code, body["stage"], body["code"]), (4, "output", "output_failed"))
        self.assertTrue(body["output_reserved"] and body["manifest_may_exist"])
        self.assertEqual(self.audit(out_dir)["status"], "verified")

    def test_stdout_interrupt_keeps_flags(self):
        class Interrupting:
            def write(self, _):
                raise KeyboardInterrupt()

            def flush(self):
                pass

        err = io.StringIO()
        with mock.patch.object(sys, "stdout", Interrupting()), contextlib.redirect_stderr(err):
            code = ro.main(self.build_argv())
        body = json.loads(err.getvalue())
        self.assertEqual((code, body["code"]), (130, "interrupted"))
        self.assertTrue(body["output_reserved"] and body["manifest_may_exist"])

    def test_stderr_failure_does_not_change_exit(self):
        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                pass

        with mock.patch.object(sys, "stderr", Broken()):
            self.assertEqual(ro.main(["bogus"]), 2)


class DockerfileTests(unittest.TestCase):
    def test_static_contract(self):
        path = os.path.join(HERE, "Dockerfile")
        if not os.path.exists(path):
            self.skipTest("Dockerfile not present beside tests")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertEqual(
            lines[0],
            "FROM python:3.11.16-slim-trixie@sha256:"
            "e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e")
        self.assertNotIn("REPLACE", text)
        self.assertIn("COPY revenue_json.py revenue_observation.py /app/", lines)
        self.assertIn("USER 1000:1000", lines)
        self.assertIn('ENTRYPOINT ["python", "/app/revenue_observation.py"]', lines)
        self.assertIn('CMD ["--help"]', lines)
        for forbidden in ("pip", "ENV ", "ARG ", "test_"):
            self.assertNotIn(forbidden, "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
