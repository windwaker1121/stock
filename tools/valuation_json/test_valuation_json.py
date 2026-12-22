"""Unit tests (stdlib unittest, synthetic data only, no network/DB/subprocess).

NOTE: written without being executed; pending Codex review/run.
"""

import contextlib
import hashlib
import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock

import valuation_json as vj

HERE = os.path.dirname(os.path.abspath(__file__))
DATE = "2026-12-21"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def twse_row(code="2330", **over):
    row = {"Date": "20261221", "Code": code, "Name": "Name",
           "ClosePrice": "10.50", "DividendYield": "2.00",
           "DividendYear": "114", "PEratio": "15.00", "PBratio": "1.20",
           "FiscalYearQuarter": "2026Q3"}
    row.update(over)
    return row


def tpex_row(code="6488", **over):
    row = {"Date": "1151221", "SecuritiesCompanyCode": code,
           "CompanyName": "Co", "PriceEarningRatio": "12.00",
           "DividendPerShare": "1.00000000", "YieldRatio": "3.00",
           "PriceBookRatio": "2.00"}
    row.update(over)
    return row


def body(rows):
    return json.dumps(rows).encode("utf-8")


def parse(rows, market="twse", date=DATE):
    raw = rows if isinstance(rows, bytes) else body(rows)
    return vj.parse_response(raw, sha(raw), market, date)


class Base(unittest.TestCase):
    def assertFails(self, code, fn, *args):
        with self.assertRaises(vj.ParserFailure) as cm:
            fn(*args)
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(cm.exception.stage, vj.CODE_STAGE[code])
        return cm.exception

    def fails(self, code, rows, market="twse", date=DATE):
        raw = rows if isinstance(rows, bytes) else body(rows)
        return self.assertFails(code, vj.parse_response, raw, sha(raw),
                                market, date)


class SchemaTests(Base):
    def test_twse_root_exact(self):
        res = parse([twse_row()])
        self.assertEqual(set(res), {
            "schema", "command", "status", "profile", "proposed", "market",
            "expected_date", "input_sha256", "body_bytes", "summary",
            "observations", "claims"})
        self.assertEqual(res["schema"], "valuation-observation-inspect/1")
        self.assertEqual(res["command"], "inspect")
        self.assertEqual(res["status"], "parsed")
        self.assertEqual(res["profile"], "twse-valuation-json-observed/1")
        self.assertIs(res["proposed"], True)
        self.assertEqual(res["claims"], {
            "source_authenticity_verified": False,
            "historical_availability_verified": False,
            "evidence_independently_verified": False,
            "database_applied": False})
        self.assertEqual(set(res["summary"]),
                         {"rows", "source_date_counts", "measurements"})

    def test_tpex_profile(self):
        res = parse([tpex_row()], "tpex")
        self.assertEqual(res["profile"], "tpex-valuation-json-observed/1")
        self.assertEqual(res["observations"][0]["source_date_iso"], DATE)

    def test_observation_exact(self):
        row = twse_row()
        raw = body([row])
        res = vj.parse_response(raw, sha(raw), "twse", DATE)
        ob = res["observations"][0]
        self.assertEqual(set(ob), {
            "market", "source_file_sha256", "row_index", "company_code_raw",
            "source_date_raw", "source_date_iso", "measurements", "raw",
            "issuer_id", "published_at", "first_seen_at", "revision_seq",
            "currency", "readiness", "publication_verified",
            "first_seen_verified", "revision_history_complete", "blockers"})
        self.assertEqual(ob["blockers"], [
            "issuer_id_unresolved", "publication_time_unknown",
            "first_seen_unverified", "revision_seq_not_provided_by_source",
            "currency_unconfirmed", "source_date_semantics_not_verified",
            "measurement_semantics_not_fully_verified"])
        for k in ("issuer_id", "published_at", "first_seen_at",
                  "revision_seq", "currency"):
            self.assertIsNone(ob[k])
        for k in ("readiness", "publication_verified", "first_seen_verified",
                  "revision_history_complete"):
            self.assertIs(ob[k], False)
        self.assertEqual(ob["raw"], row)
        self.assertEqual(ob["row_index"], 0)
        self.assertEqual(ob["source_file_sha256"], sha(raw))
        self.assertEqual(ob["company_code_raw"], "2330")
        self.assertEqual(ob["source_date_raw"], "20261221")
        self.assertEqual(
            list(ob["measurements"]),
            ["ClosePrice", "DividendYield", "PEratio", "PBratio"])
        self.assertEqual(ob["measurements"]["ClosePrice"], {
            "source_field": "ClosePrice", "raw": "10.50",
            "value": "10.50", "status": "numeric"})
        self.assertEqual(res["body_bytes"], len(raw))

    def test_tpex_measurement_order(self):
        ob = parse([tpex_row()], "tpex")["observations"][0]
        self.assertEqual(list(ob["measurements"]), [
            "PriceEarningRatio", "DividendPerShare", "YieldRatio",
            "PriceBookRatio"])
        self.assertNotIn("ClosePrice", ob["measurements"])

    def test_result_ownership_and_raw_unchanged(self):
        rows = [twse_row("1101"), twse_row("1102")]
        raw = body(rows)
        r1 = vj.parse_response(raw, sha(raw), "twse", DATE)
        r1["observations"][0]["raw"]["Name"] = "mutated"
        r1["observations"][0]["blockers"].append("x")
        r2 = vj.parse_response(raw, sha(raw), "twse", DATE)
        self.assertEqual(r2["observations"][0]["raw"]["Name"], "Name")
        self.assertEqual(len(r2["observations"][0]["blockers"]), 7)
        self.assertEqual(raw, body(rows))
        self.assertEqual([o["row_index"] for o in r2["observations"]], [0, 1])

    def test_keys_exact(self):
        r = twse_row()
        del r["Name"]
        self.fails("keys_mismatch", [r])
        self.fails("keys_mismatch", [twse_row(Extra="1")])
        self.fails("keys_mismatch", [tpex_row()], "twse")
        self.fails("keys_mismatch", [twse_row()], "tpex")

    def test_types(self):
        self.fails("top_not_array", {"a": "b"})
        self.fails("top_not_array", b'"x"')
        self.fails("empty_array", [])
        self.fails("row_not_object", [[]])
        self.fails("row_not_object", ["x"])
        self.fails("value_not_string", [twse_row(Name=None)])
        self.fails("value_not_string", [twse_row(Name=True)])
        self.fails("value_not_string", [twse_row(Name=["a"])])
        self.fails("value_not_string", [twse_row(ClosePrice=None)])

    def test_caps(self):
        self.fails("too_many_rows", [{}] * 20001)
        self.fails("string_too_long", [twse_row(Name="a" * 16385)])
        parse([twse_row(Name="a" * 16384)])
        self.fails("string_too_long", [twse_row(Name="中" * 5462)])
        parse([twse_row(Name="中" * 5461)])

    def test_row_cap_ok(self):
        rows = [twse_row("%04d" % i) for i in range(1000)]
        self.assertEqual(parse(rows)["summary"]["rows"], 1000)


class FieldTests(Base):
    def test_codes(self):
        self.assertEqual(
            parse([twse_row("0050")])["observations"][0]["company_code_raw"],
            "0050")
        for bad in ("", "123", "12345", "123a", " 123", "123 ", "１２３４", "1234\n"):
            self.fails("code_invalid", [twse_row(bad)])
            self.fails("code_invalid", [tpex_row(bad)], "tpex")

    def test_duplicate_code(self):
        self.fails("code_duplicate", [twse_row("1101"), twse_row("1101")])
        self.fails("code_duplicate",
                   [tpex_row("1101"), tpex_row("1101", CompanyName="Other")],
                   "tpex")

    def test_opaque(self):
        for field in ("Name", "DividendYear", "FiscalYearQuarter"):
            self.fails("opaque_empty", [twse_row(**{field: ""})])
        self.fails("opaque_empty", [tpex_row(CompanyName="")], "tpex")
        ob = parse([twse_row(Name=" ", DividendYear="N/A",
                             FiscalYearQuarter="-")])["observations"][0]
        self.assertEqual(ob["raw"]["Name"], " ")
        self.assertEqual(ob["raw"]["DividendYear"], "N/A")
        self.assertEqual(ob["raw"]["FiscalYearQuarter"], "-")
        ob = parse([tpex_row(CompanyName="N/A")], "tpex")["observations"][0]
        self.assertEqual(ob["raw"]["CompanyName"], "N/A")

    def test_twse_dates(self):
        ok = [("20000229", "2000-02-29"), ("20240229", "2024-02-29"),
              ("00010101", "0001-01-01"), ("99991231", "9999-12-31")]
        for raw_date, iso in ok:
            res = parse([twse_row(Date=raw_date)], date=iso)
            self.assertEqual(res["observations"][0]["source_date_iso"], iso)
            self.assertEqual(res["summary"]["source_date_counts"], {iso: 1})
        for bad in ("19000229", "21000229", "20230229", "00000101",
                    "20261301", "20261200", "20261232", "2026122",
                    "202612211", "2026-12-", "2026122a", "２" * 8, "",
                    "20260431"):
            self.fails("date_invalid", [twse_row(Date=bad)])

    def test_tpex_dates(self):
        ok = [("0010101", "1912-01-01"), ("0890229", "2000-02-29"),
              ("9991231", "2910-12-31"), ("1151221", "2026-12-21")]
        for raw_date, iso in ok:
            res = parse([tpex_row(Date=raw_date)], "tpex", iso)
            self.assertEqual(res["observations"][0]["source_date_iso"], iso)
        for bad in ("0000101", "1890229", "0010230", "1151301", "115122",
                    "11512211", "115122a", "", "20261221"):
            self.fails("date_invalid", [tpex_row(Date=bad)], "tpex")

    def test_expected_date(self):
        self.fails("date_mismatch", [twse_row()], "twse", "2026-12-20")
        self.fails("date_mismatch", [tpex_row()], "tpex", "2026-12-22")
        self.fails("date_mismatch",
                   [twse_row("1101"), twse_row("1102", Date="20261220")])

    def test_expected_date_arg_validation(self):
        raw = body([twse_row()])
        for bad in ("2026-2-21", "20261221", "2026-12-21 ", "2026-02-30",
                    "0000-01-01", "2100-02-29", "２026-12-21", "",
                    "2026/12/21", None, b"2026-12-21", 20261221):
            self.assertFails("invalid_expected_date", vj.parse_response,
                             raw, sha(raw), "twse", bad)
        vj.parse_response(body([twse_row(Date="20000229")]),
                          sha(body([twse_row(Date="20000229")])),
                          "twse", "2000-02-29")

    def test_missing_allowlist(self):
        ob = parse([twse_row(ClosePrice="", DividendYield="", PEratio="")]
                   )["observations"][0]
        for f in ("ClosePrice", "DividendYield", "PEratio"):
            self.assertEqual(ob["measurements"][f], {
                "source_field": f, "raw": "", "value": None,
                "status": "source_missing"})
        ob = parse([tpex_row(PriceEarningRatio="N/A")],
                   "tpex")["observations"][0]
        self.assertEqual(ob["measurements"]["PriceEarningRatio"], {
            "source_field": "PriceEarningRatio", "raw": "N/A",
            "value": None, "status": "source_missing"})

    def test_missing_not_expanded(self):
        for tok in ("", "N/A", "-", "--", "NA", "null", "n/a", " N/A"):
            self.fails("measurement_invalid", [twse_row(PBratio=tok)])
            for f in ("DividendPerShare", "YieldRatio", "PriceBookRatio"):
                self.fails("measurement_invalid", [tpex_row(**{f: tok})],
                           "tpex")
        for tok in ("N/A", "-", "--", "NA", "null"):
            for f in ("ClosePrice", "DividendYield", "PEratio"):
                self.fails("measurement_invalid", [twse_row(**{f: tok})])
        for tok in ("", "-", "--", "NA", "null", "n/a", "N/A "):
            self.fails("measurement_invalid",
                       [tpex_row(PriceEarningRatio=tok)], "tpex")

    def test_zero_not_missing(self):
        ob = parse([tpex_row(DividendPerShare="0", YieldRatio="0.00")],
                   "tpex")["observations"][0]
        self.assertEqual(ob["measurements"]["DividendPerShare"]["status"],
                         "numeric")
        self.assertEqual(ob["measurements"]["YieldRatio"]["value"], "0.00")

    def test_numbers_ok(self):
        for tok in ("0", "0.00", "1", "10", "-1", "-0.01", "1.10", "1.000",
                    "-5.50", "100.0000", "1" * 64, "1" * 32 + "." + "1" * 32,
                    "0." + "0" * 31 + "1"):
            ob = parse([twse_row(PBratio=tok)])["observations"][0]
            m = ob["measurements"]["PBratio"]
            self.assertEqual((m["raw"], m["value"], m["status"]),
                             (tok, tok, "numeric"))

    def test_numbers_bad(self):
        for tok in ("+1", "1e3", "1E3", "1,23", " 1", "1 ", "01", "01.0",
                    "00", "-0", "-0.00", "-00", ".1", "1.", "-", "1.2.3",
                    "１", "١", "1\n", "\n1", "0x10", "Infinity",
                    "NaN", "1" * 65, "1" * 33 + "." + "1" * 32,
                    "0." + "1" * 33, "-0." + "0" * 5, "1_0"):
            self.fails("measurement_invalid", [twse_row(PBratio=tok)])

    def test_summary_counts_and_flags(self):
        rows = [
            twse_row("1001", ClosePrice="", DividendYield="0.00",
                     PEratio="-3.50", PBratio="0"),
            twse_row("1002", ClosePrice="5.00", DividendYield="",
                     PEratio="", PBratio="-0.50"),
            twse_row("1003"),
        ]
        s = parse(rows)["summary"]
        self.assertEqual(s["rows"], 3)
        self.assertEqual(s["source_date_counts"], {DATE: 3})
        m = s["measurements"]
        self.assertEqual(m["ClosePrice"], {"numeric": 2, "source_missing": 1,
                                           "zero": 0, "negative": 0})
        self.assertEqual(m["DividendYield"], {"numeric": 2,
                                              "source_missing": 1,
                                              "zero": 1, "negative": 0})
        self.assertEqual(m["PEratio"], {"numeric": 2, "source_missing": 1,
                                        "zero": 0, "negative": 1})
        self.assertEqual(m["PBratio"], {"numeric": 3, "source_missing": 0,
                                        "zero": 1, "negative": 1})
        for f in m.values():
            self.assertEqual(f["numeric"] + f["source_missing"], 3)

    def test_tpex_summary(self):
        rows = [tpex_row("1001", PriceEarningRatio="N/A",
                         DividendPerShare="0", YieldRatio="0.00"),
                tpex_row("1002")]
        m = parse(rows, "tpex")["summary"]["measurements"]
        self.assertEqual(m["PriceEarningRatio"]["source_missing"], 1)
        self.assertEqual(m["DividendPerShare"]["zero"], 1)
        self.assertEqual(m["YieldRatio"]["zero"], 1)
        self.assertEqual(m["PriceBookRatio"]["numeric"], 2)


class JsonTests(Base):
    def test_numeric_tokens(self):
        for text in (b"[1]", b"[1.5]", b"[1e5]", b"[1E999999999]",
                     b"[-0]", b"[" + b"9" * 10000 + b"]",
                     b'[{"Date": 1}]', b"[0.0]", b'[{"a":[2]}]'):
            self.fails("numeric_token", text)

    def test_nonfinite(self):
        for text in (b"[NaN]", b"[Infinity]", b"[-Infinity]"):
            self.fails("nonfinite_constant", text)

    def test_duplicate_keys(self):
        row = json.dumps(twse_row())[:-1] + ', "Name": "again"}'
        self.fails("duplicate_key", ("[" + row + "]").encode())
        self.fails("duplicate_key", b'[{"a":"1","a":"1"}]')
        self.fails("duplicate_key", b'[[{"a":"1","a":"2"}]]')

    def test_invalid_json(self):
        for text in (b"[", b"", b"[,]", b"[{]", b"not json", b"[] x",
                     b"[{'a':'b'}]", b'["a",]'):
            if text == b"":
                continue
            self.fails("json_invalid", text)

    def test_deep_nesting_rejected(self):
        raw = b"[" * 100000 + b"]" * 100000
        with self.assertRaises(vj.ParserFailure) as cm:
            vj.parse_response(raw, sha(raw), "twse", DATE)
        self.assertIn(cm.exception.stage, ("json", "schema"))
        raw = b"[" * 3000 + b"]" * 3000
        with self.assertRaises(vj.ParserFailure):
            vj.parse_response(raw, sha(raw), "twse", DATE)

    def test_surrogates(self):
        self.fails("invalid_unicode",
                   b'[{"Name":"\\ud800"}]')
        self.fails("invalid_unicode", b'[{"\\udc00":"x"}]')
        text = json.dumps(twse_row(Name="\\ud800")).replace("\\\\", "\\")
        self.fails("invalid_unicode", ("[" + text + "]").encode())

    def test_valid_unicode_escape_preserved(self):
        raw = json.dumps([twse_row(Name="中\U0001F600")]).encode()
        ob = parse(raw)["observations"][0]
        self.assertEqual(ob["raw"]["Name"], "中\U0001F600")

    def test_utf8_bom(self):
        raw = b"\xef\xbb\xbf" + body([twse_row()])
        self.fails("bom_present", raw)

    def test_invalid_utf8(self):
        for raw in (b"[\xff]", b'["\xc3"]', b"\xed\xa0\x80"):
            self.fails("invalid_utf8", raw)

    def test_body_limits_before_hash(self):
        self.assertFails("empty_body", vj.parse_response, b"", "0" * 64,
                         "twse", DATE)
        self.assertFails("body_too_large", vj.parse_response,
                         b"x" * (8388608 + 1), "0" * 64, "twse", DATE)

    def test_hash(self):
        raw = body([twse_row()])
        self.assertFails("hash_mismatch", vj.parse_response, raw, "0" * 64,
                         "twse", DATE)
        flipped = bytearray(raw)
        flipped[-1] ^= 1
        self.assertFails("hash_mismatch", vj.parse_response, bytes(flipped),
                         sha(raw), "twse", DATE)

    def test_arg_validation(self):
        raw = body([twse_row()])
        good = sha(raw)
        for bad in (raw.decode(), bytearray(raw), memoryview(raw), None):
            self.assertFails("invalid_raw", vj.parse_response, bad, good,
                             "twse", DATE)
        for bad in (good.upper(), good[:-1], good + "0", "g" * 64, None,
                    good.encode(), ""):
            self.assertFails("invalid_hash", vj.parse_response, raw, bad,
                             "twse", DATE)
        for bad in ("TWSE", "twse ", "", None, "other", b"twse"):
            self.assertFails("invalid_market", vj.parse_response, raw, good,
                             bad, DATE)

    def test_unexpected_passthrough(self):
        raw = body([twse_row()])
        with mock.patch.object(vj.hashlib, "sha256",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                vj.parse_response(raw, sha(raw), "twse", DATE)


class FailureLabelTests(unittest.TestCase):
    def test_unknown_labels_sanitised(self):
        for stage, code in (("x", "y"), ("fields", "date_invalid"),
                            ("json", "unexpected_error"), (1, 2),
                            ("fields", "/secret/path")):
            if CODE_OK(stage, code):
                continue
            pf = vj.ParserFailure(stage, code)
            self.assertEqual((pf.stage, pf.code),
                             ("internal", "unknown_failure_label"))
            self.assertNotIn("secret", str(pf))

    def test_mapping_complete(self):
        pf = vj.ParserFailure("fields", "date_invalid")
        self.assertEqual((pf.stage, pf.code), ("fields", "date_invalid"))
        for code, stage in vj.CODE_STAGE.items():
            pf = vj.ParserFailure(stage, code)
            self.assertEqual((pf.stage, pf.code), (stage, code))
            self.assertTrue(re.fullmatch(r"[a-z0-9_]+", pf.stage + pf.code))


def CODE_OK(stage, code):
    return vj.CODE_STAGE.get(code) == stage


class FileTests(Base):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = self._td.name

    def write(self, raw, name="in.json"):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as fh:
            fh.write(raw)
        return path

    def test_ok(self):
        raw = body([twse_row()])
        path = self.write(raw)
        res = vj.inspect_file(path, sha(raw), "twse", DATE)
        self.assertEqual(res, vj.parse_response(raw, sha(raw), "twse", DATE))
        self.assertEqual(os.listdir(self.dir), ["in.json"])

    def test_param_validation_before_io(self):
        raw = body([twse_row()])
        with mock.patch.object(vj.os, "open",
                               side_effect=AssertionError("io")):
            for bad in ("", None, b"x", "a\0b", "\udc80\ud800"):
                self.assertFails("invalid_path", vj.inspect_file, bad,
                                 sha(raw), "twse", DATE)
            self.assertFails("invalid_hash", vj.inspect_file, "/x", "bad",
                             "twse", DATE)
            self.assertFails("invalid_market", vj.inspect_file, "/x",
                             sha(raw), "nyse", DATE)
            self.assertFails("invalid_expected_date", vj.inspect_file, "/x",
                             sha(raw), "twse", "2026-02-30")

    def test_missing_file(self):
        self.assertFails("open_failed", vj.inspect_file,
                         os.path.join(self.dir, "none"), "0" * 64, "twse",
                         DATE)

    def test_symlink_rejected(self):
        raw = body([twse_row()])
        target = self.write(raw)
        link = os.path.join(self.dir, "link.json")
        os.symlink(target, link)
        self.assertFails("open_failed", vj.inspect_file, link, sha(raw),
                         "twse", DATE)

    def test_directory_rejected(self):
        self.assertFails("not_regular_file", vj.inspect_file, self.dir,
                         "0" * 64, "twse", DATE)

    def test_fifo_rejected(self):
        fifo = os.path.join(self.dir, "fifo")
        os.mkfifo(fifo)
        self.assertFails("not_regular_file", vj.inspect_file, fifo,
                         "0" * 64, "twse", DATE)

    def test_too_large_and_empty(self):
        path = self.write(b"x" * (8388608 + 1))
        self.assertFails("body_too_large", vj.inspect_file, path, "0" * 64,
                         "twse", DATE)
        path = self.write(b"", "empty.json")
        self.assertFails("empty_body", vj.inspect_file, path, "0" * 64,
                         "twse", DATE)

    def test_fd_closed_once(self):
        raw = body([twse_row()])
        path = self.write(raw)
        real = os.close
        calls = []

        def spy(fd):
            calls.append(fd)
            real(fd)

        with mock.patch.object(vj.os, "close", side_effect=spy):
            vj.inspect_file(path, sha(raw), "twse", DATE)
        self.assertEqual(len(calls), 1)
        calls.clear()
        with mock.patch.object(vj.os, "close", side_effect=spy):
            self.assertFails("not_regular_file", vj.inspect_file, self.dir,
                             "0" * 64, "twse", DATE)
        self.assertEqual(len(calls), 1)

    def test_open_flags(self):
        raw = body([twse_row()])
        path = self.write(raw)
        seen = []
        real = os.open

        def spy(p, flags, *a):
            seen.append(flags)
            return real(p, flags, *a)

        with mock.patch.object(vj.os, "open", side_effect=spy):
            vj.inspect_file(path, sha(raw), "twse", DATE)
        flags = seen[0]
        self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
        for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"):
            self.assertTrue(flags & getattr(os, name))
        self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT
                                  | os.O_TRUNC))


class CliTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = self._td.name

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vj.main(argv)
        return code, out.getvalue(), err.getvalue()

    def argv(self, path, raw, market="twse", date=DATE, hash_=None):
        return ["inspect", "--input", path, "--expected-sha256",
                hash_ or sha(raw), "--market", market, "--expected-date",
                date]

    def write(self, raw):
        path = os.path.join(self.dir, "secret_name.json")
        with open(path, "wb") as fh:
            fh.write(raw)
        return path

    def check_error(self, err, command, stage, code):
        self.assertEqual(err.count("\n"), 1)
        self.assertTrue(err.endswith("\n"))
        self.assertEqual(json.loads(err), {
            "schema": "valuation-observation-error/1", "command": command,
            "status": "error", "stage": stage, "code": code})
        self.assertNotIn("secret_name", err)
        self.assertNotIn(self.dir, err)

    def test_success(self):
        raw = body([twse_row("2330", Name="台積")])
        code, out, err = self.run_cli(self.argv(self.write(raw), raw))
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(out.endswith("\n"))
        self.assertTrue(out.isascii())
        parsed = json.loads(out)
        self.assertEqual(parsed["status"], "parsed")
        expected = json.dumps(parsed, ensure_ascii=True, allow_nan=False,
                              sort_keys=True, separators=(",", ":")) + "\n"
        self.assertEqual(out, expected)
        self.assertEqual(parsed["observations"][0]["raw"]["Name"],
                         "台積")

    def test_help_does_not_read_input(self):
        with mock.patch.object(vj, "inspect_file",
                               side_effect=AssertionError("read")):
            code, out, err = self.run_cli(["--help"])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("inspect", out)

    def test_help_aliases_rejected(self):
        with mock.patch.object(vj, "inspect_file",
                               side_effect=AssertionError("read")):
            for argv, cmd in ((["-h"], None),
                              (["inspect", "--help"], "inspect"),
                              (["inspect", "-h"], "inspect")):
                code, out, err = self.run_cli(argv)
                self.assertEqual((code, out), (2, ""), argv)
                self.check_error(err, cmd, "arguments", "invalid_arguments")

    def test_hash_mismatch_exit2(self):
        raw = body([twse_row()])
        code, out, err = self.run_cli(
            self.argv(self.write(raw), raw, hash_="0" * 64))
        self.assertEqual((code, out), (2, ""))
        self.check_error(err, "inspect", "body", "hash_mismatch")

    def test_validation_rejects_exit2(self):
        raw = body([twse_row("1101"), twse_row("1101")])
        code, out, err = self.run_cli(self.argv(self.write(raw), raw))
        self.assertEqual((code, out), (2, ""))
        self.check_error(err, "inspect", "fields", "code_duplicate")

    def test_deep_json_exit2(self):
        raw = b"[" * 100000 + b"]" * 100000
        code, out, err = self.run_cli(self.argv(self.write(raw), raw))
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(json.loads(err)["status"], "error")

    def test_usage_errors(self):
        h = "0" * 64
        good = ["inspect", "--input", "p", "--expected-sha256", h,
                "--market", "twse", "--expected-date", DATE]
        cases = [
            [], ["bogus"], ["inspect"], good[:-2], good + ["--market", "tpex"],
            good[:1] + ["--inp", "p"] + good[3:],
            ["inspect", "--input=p"] + good[3:],
            good[:-2] + ["--unknown", "x"],
            ["inspect", "--input", "p", "--input", "q", "--market", "twse",
             "--expected-date", DATE],
            ["--help", "extra"], ["inspect", "--help", "x"],
        ]
        for argv in cases:
            code, out, err = self.run_cli(argv)
            self.assertEqual((code, out), (2, ""), argv)
            cmd = "inspect" if argv[:1] == ["inspect"] else None
            self.check_error(err, cmd, "arguments", "invalid_arguments")

    def test_non_string_argv(self):
        for argv in ([b"inspect"], ["inspect", 1], "inspect", [None], 5):
            code, out, err = self.run_cli(argv)
            self.assertEqual((code, out), (2, ""))
            self.check_error(err, None, "arguments", "invalid_arguments")

    def test_invalid_values_exit2(self):
        raw = body([twse_row()])
        path = self.write(raw)
        code, _, err = self.run_cli(self.argv(path, raw, market="nyse"))
        self.assertEqual(code, 2)
        self.check_error(err, "inspect", "arguments", "invalid_market")
        code, _, err = self.run_cli(self.argv(path, raw, date="2026-2-1"))
        self.assertEqual(code, 2)
        self.check_error(err, "inspect", "arguments", "invalid_expected_date")
        code, _, err = self.run_cli(self.argv("", raw))
        self.assertEqual(code, 2)
        self.check_error(err, "inspect", "arguments", "invalid_path")

    def test_missing_file_masked(self):
        raw = body([twse_row()])
        path = os.path.join(self.dir, "secret_name_missing.json")
        code, out, err = self.run_cli(self.argv(path, raw))
        self.assertEqual((code, out), (2, ""))
        self.check_error(err, "inspect", "source_file", "open_failed")

    def test_unexpected_exit4_masked(self):
        raw = body([twse_row()])
        path = self.write(raw)
        with mock.patch.object(vj, "inspect_file",
                               side_effect=RuntimeError("secret_name boom")):
            code, out, err = self.run_cli(self.argv(path, raw))
        self.assertEqual((code, out), (4, ""))
        self.check_error(err, "inspect", "internal", "unexpected_error")
        self.assertNotIn("boom", err)

    def test_unknown_labels_exit4(self):
        raw = body([twse_row()])
        path = self.write(raw)
        for exc in (vj.ParserFailure("anything", "secret_name"),
                    vj.ParserFailure("fields", "unexpected_error")):
            with mock.patch.object(vj, "inspect_file", side_effect=exc):
                code, out, err = self.run_cli(self.argv(path, raw))
            self.assertEqual((code, out), (4, ""))
            self.check_error(err, "inspect", "internal",
                             "unknown_failure_label")

    def test_tampered_failure_not_trusted(self):
        raw = body([twse_row()])
        path = self.write(raw)
        exc = vj.ParserFailure("fields", "date_invalid")
        exc._stage = "arguments"
        exc._code = "secret_name"
        with mock.patch.object(vj, "inspect_file", side_effect=exc):
            code, out, err = self.run_cli(self.argv(path, raw))
        self.assertEqual(code, 4)
        self.check_error(err, "inspect", "internal", "unknown_failure_label")

    def test_keyboard_interrupt(self):
        raw = body([twse_row()])
        path = self.write(raw)
        with mock.patch.object(vj, "inspect_file",
                               side_effect=KeyboardInterrupt()):
            code, out, err = self.run_cli(self.argv(path, raw))
        self.assertEqual((code, out), (130, ""))
        self.check_error(err, "inspect", "interrupt", "keyboard_interrupt")

    def test_output_failure(self):
        class BadOut:
            def write(self, _):
                raise OSError("disk secret_name")

            def flush(self):
                raise OSError("x")

        raw = body([twse_row()])
        path = self.write(raw)
        err = io.StringIO()
        with contextlib.redirect_stdout(BadOut()), \
                contextlib.redirect_stderr(err):
            code = vj.main(self.argv(path, raw))
        self.assertEqual(code, 4)
        self.check_error(err.getvalue(), "inspect", "output", "output_failed")

    def test_help_output_failure(self):
        class BadOut:
            def write(self, _):
                raise OSError("x")

            def flush(self):
                pass

        err = io.StringIO()
        with contextlib.redirect_stdout(BadOut()), \
                contextlib.redirect_stderr(err):
            code = vj.main(["--help"])
        self.assertEqual(code, 4)
        self.check_error(err.getvalue(), None, "output", "output_failed")

    def test_input_file_not_modified(self):
        raw = body([twse_row()])
        path = self.write(raw)
        self.run_cli(self.argv(path, raw))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), raw)
        self.assertEqual(os.listdir(self.dir), ["secret_name.json"])


class DockerfileTests(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(HERE, "Dockerfile"), encoding="utf-8") as fh:
            self.text = fh.read()
        self.lines = [ln for ln in self.text.splitlines() if ln.strip()]

    def test_pinned_base(self):
        self.assertEqual(
            self.lines[0],
            "FROM python:3.11.16-slim-trixie@sha256:"
            "e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e")
        self.assertEqual(self.text.count("FROM "), 1)
        self.assertNotRegex(self.text, r"(?i)placeholder|<digest>|TODO")

    def test_contract(self):
        self.assertIn("WORKDIR /app", self.lines)
        self.assertIn("USER 1000:1000", self.lines)
        self.assertIn("ENV PYTHONDONTWRITEBYTECODE=1", self.lines)
        copies = [ln for ln in self.lines if ln.startswith("COPY ")]
        self.assertEqual(copies, ["COPY valuation_json.py /app/valuation_json.py"])
        self.assertIn('ENTRYPOINT ["python", "/app/valuation_json.py"]',
                      self.lines)
        self.assertIn('CMD ["--help"]', self.lines)
        for word in ("pip", "wheel", "requirements", "ADD ", "curl", "http"):
            self.assertNotIn(word, self.text)


class PurityTests(unittest.TestCase):
    def test_source_has_no_forbidden_imports(self):
        with open(os.path.join(HERE, "valuation_json.py"),
                  encoding="utf-8") as fh:
            src = fh.read()
        for pattern in (r"^\s*import\s+(socket|urllib|http|requests|sqlite3|"
                        r"subprocess|random|time|datetime|dotenv)\b",
                        r"^\s*from\s+(socket|urllib|http|datetime|time)\b",
                        r"os\.environ|getenv"):
            self.assertIsNone(re.search(pattern, src, re.M), pattern)


if __name__ == "__main__":
    unittest.main()
