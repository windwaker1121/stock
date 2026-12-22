"""Offline unit tests for revenue_json.py (no network, DB, subprocess or env).

Not executed by the author; Codex runs them independently.
"""

import ast
import contextlib
import hashlib
import io
import json
import os
import signal
import tempfile
import unittest
from unittest import mock

import revenue_json as rj

HERE = os.path.dirname(os.path.abspath(__file__))
PERIOD = "2026-11"
DEFAULT = object()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def make_row(code="0050", period="11511", date="1151217", rev="123", over=None):
    row = {
        "出表日期": date,
        "資料年月": period,
        "公司代號": code,
        "公司名稱": "測試公司",
        "產業別": "水泥工業",
        "營業收入-當月營收": rev,
        "營業收入-上月營收": "100",
        "營業收入-去年當月營收": "90",
        "營業收入-上月比較增減(%)": "23.00",
        "營業收入-去年同月增減(%)": "36.67",
        "累計營業收入-當月累計營收": "1,000",
        "累計營業收入-去年累計營收": "900",
        "累計營業收入-前期比較增減(%)": "11.11",
        "備註": "-",
    }
    if over:
        row.update(over)
    return row


def doc(rows):
    return json.dumps(rows, ensure_ascii=False).encode("utf-8")


class Base(unittest.TestCase):
    def parse(self, raw, market="twse", period=PERIOD):
        return rj.parse_response(raw, sha(raw), market, period)

    def reject(self, raw, code, market="twse", period=PERIOD):
        with self.assertRaises(rj.ParserFailure) as cm:
            self.parse(raw, market, period)
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(cm.exception.stage, rj.ERRORS[code])

    def reject_rows(self, rows, code, period=PERIOD):
        self.reject(doc(rows), code, period=period)


class SuccessShapeTests(Base):
    def setUp(self):
        self.rows = [
            make_row("0050", rev="-5", date="1151217"),
            make_row("1101", rev="0", date="1151218"),
        ]
        self.raw = doc(self.rows)
        self.result = self.parse(self.raw)

    def test_root_exact_keys_and_values(self):
        r = self.result
        self.assertEqual(
            set(r),
            {"schema", "command", "status", "profile", "proposed", "market",
             "expected_period", "input_sha256", "body_bytes", "summary",
             "observations", "claims"},
        )
        self.assertEqual(r["schema"], "revenue-observation-inspect/1")
        self.assertEqual(r["command"], "inspect")
        self.assertEqual(r["status"], "parsed")
        self.assertEqual(r["profile"], "tw-monthly-revenue-json-observed/1")
        self.assertIs(r["proposed"], True)
        self.assertEqual(r["market"], "twse")
        self.assertEqual(r["expected_period"], PERIOD)
        self.assertEqual(r["input_sha256"], sha(self.raw))
        self.assertEqual(r["body_bytes"], len(self.raw))
        self.assertEqual(
            r["claims"],
            {"source_authenticity_verified": False,
             "historical_availability_verified": False,
             "evidence_independently_verified": False,
             "database_applied": False},
        )
        for v in r["claims"].values():
            self.assertIs(v, False)

    def test_summary(self):
        s = self.result["summary"]
        self.assertEqual(set(s), {"rows", "negative_monthly_revenue",
                                  "zero_monthly_revenue", "report_date_counts"})
        self.assertEqual(s["rows"], 2)
        self.assertEqual(s["negative_monthly_revenue"], 1)
        self.assertEqual(s["zero_monthly_revenue"], 1)
        self.assertEqual(s["report_date_counts"],
                         {"2026-12-17": 1, "2026-12-18": 1})

    def test_observation_keys_flags_types_order(self):
        obs = self.result["observations"]
        self.assertEqual([o["row_index"] for o in obs], [0, 1])
        self.assertEqual([o["company_code_raw"] for o in obs], ["0050", "1101"])
        expected_keys = {
            "market", "source_file_sha256", "row_index", "company_code_raw",
            "source_period_raw", "source_period_month", "report_date_raw",
            "report_date_iso", "monthly_revenue_amount", "raw", "unit",
            "currency", "accounting_basis", "published_at", "revision_seq",
            "issuer_id", "first_seen_at", "publication_verified",
            "first_seen_verified", "revision_history_complete", "readiness",
            "blockers",
        }
        for o in obs:
            self.assertEqual(set(o), expected_keys)
            self.assertEqual(o["market"], "twse")
            self.assertEqual(o["source_file_sha256"], sha(self.raw))
            self.assertIs(type(o["row_index"]), int)
            self.assertEqual(o["source_period_raw"], "11511")
            self.assertEqual(o["source_period_month"], "2026-11")
            for k in ("unit", "currency", "accounting_basis", "published_at",
                      "revision_seq", "issuer_id", "first_seen_at"):
                self.assertIsNone(o[k])
            for k in ("publication_verified", "first_seen_verified",
                      "revision_history_complete", "readiness"):
                self.assertIs(o[k], False)
            self.assertEqual(o["blockers"], [
                "unit_unconfirmed", "currency_unconfirmed",
                "accounting_basis_unconfirmed", "issuer_id_unresolved",
                "publication_time_unknown",
                "revision_seq_not_provided_by_source", "first_seen_unverified",
                "period_semantics_not_source_verified"])
            self.assertIs(type(o["monthly_revenue_amount"]), str)
        self.assertEqual(obs[0]["monthly_revenue_amount"], "-5")
        self.assertEqual(obs[0]["report_date_iso"], "2026-12-17")
        self.assertEqual(obs[1]["monthly_revenue_amount"], "0")

    def test_raw_equivalence_and_independence(self):
        for obs, row in zip(self.result["observations"], json.loads(self.raw)):
            self.assertEqual(obs["raw"], row)
            self.assertEqual(len(obs["raw"]), 14)
            self.assertIsNot(obs["raw"], row)
        self.result["observations"][0]["raw"]["備註"] = "mutated"
        self.result["observations"][0]["blockers"].append("x")
        again = self.parse(self.raw)
        self.assertEqual(again["observations"][0]["raw"]["備註"], "-")
        self.assertEqual(len(again["observations"][0]["blockers"]), 8)

    def test_field_names_literal(self):
        self.assertEqual(len(rj.FIELDS), 14)
        self.assertEqual(rj.FIELDS[0], "出表日期")
        self.assertEqual(rj.FIELDS[5], "營業收入-當月營收")
        self.assertEqual(rj.FIELDS[13], "備註")

    def test_json_serializable_strict(self):
        json.dumps(self.result, allow_nan=False)


class OpaqueFieldTests(Base):
    def test_other_thirteen_fields_opaque(self):
        odd = {
            "公司名稱": "  名稱 \t",
            "產業別": "",
            "營業收入-上月營收": "1e3",
            "營業收入-去年當月營收": "-0",
            "營業收入-上月比較增減(%)": "１２.５%",
            "營業收入-去年同月增減(%)": "N/A",
            "累計營業收入-當月累計營收": " 007 ",
            "累計營業收入-去年累計營收": "\u0000x",
            "累計營業收入-前期比較增減(%)": "+5.0",
            "備註": "",
        }
        raw = doc([make_row(over=odd)])
        res = self.parse(raw)
        for k, v in odd.items():
            self.assertEqual(res["observations"][0]["raw"][k], v)

    def test_nul_and_valid_surrogate_pair_preserved(self):
        text = json.dumps([make_row(over={"備註": "NOTE"})])
        text = text.replace('"NOTE"', '"a\\u0000b\\ud83d\\ude00"')
        res = self.parse(text.encode("utf-8"))
        self.assertEqual(res["observations"][0]["raw"]["備註"], "a\x00b\U0001F600")


class AmountTests(Base):
    def test_grammar_accept(self):
        for amt in ["0", "5", "-5", "10", "-10", "9007199254740993",
                    "-9007199254740993", "9007199254740992"]:
            with self.subTest(amt=amt):
                res = self.parse(doc([make_row(rev=amt)]))
                got = res["observations"][0]["monthly_revenue_amount"]
                self.assertIs(type(got), str)
                self.assertEqual(got, amt)

    def test_2_pow_53_plus_1_exact(self):
        res = self.parse(doc([make_row(rev=str(2 ** 53 + 1))]))
        self.assertEqual(res["observations"][0]["monthly_revenue_amount"],
                         "9007199254740993")

    def test_grammar_reject(self):
        for amt in ["", "-", "-0", "00", "007", "-007", "+5", "1,234", " 12",
                    "12 ", "1e3", "1E3", "12.0", ".5", "5.", "１２", "٣",
                    "5\n", "0x1", "--5", "NaN", "Infinity", "-0.0"]:
            with self.subTest(amt=amt):
                self.reject_rows([make_row(rev=amt)], "monthly_revenue_invalid")

    def test_digit_limit(self):
        ok = "9" * 64
        self.assertEqual(
            self.parse(doc([make_row(rev=ok)]))["observations"][0]["monthly_revenue_amount"], ok)
        self.assertEqual(
            self.parse(doc([make_row(rev="-" + ok)]))["observations"][0]["monthly_revenue_amount"],
            "-" + ok)
        self.reject_rows([make_row(rev="9" * 65)], "monthly_revenue_too_long")
        self.reject_rows([make_row(rev="-" + "9" * 65)], "monthly_revenue_too_long")

    def test_counts(self):
        rows = [make_row("0001", rev="-1"), make_row("0002", rev="-20"),
                make_row("0003", rev="0"), make_row("0004", rev="7")]
        s = self.parse(doc(rows))["summary"]
        self.assertEqual((s["negative_monthly_revenue"], s["zero_monthly_revenue"]), (2, 1))


class DateTests(Base):
    def test_report_date_valid(self):
        for raw_date, iso in [("0890229", "2000-02-29"), ("1130229", "2024-02-29"),
                              ("0010101", "1912-01-01"), ("9991231", "2910-12-31"),
                              ("1151217", "2026-12-17"), ("1160110", "2027-01-10")]:
            with self.subTest(d=raw_date):
                res = self.parse(doc([make_row(date=raw_date)]))
                o = res["observations"][0]
                self.assertEqual(o["report_date_iso"], iso)
                self.assertEqual(o["report_date_raw"], raw_date)

    def test_report_date_invalid(self):
        for bad in ["0900229", "1150229", "0001231", "1151232", "1150001",
                    "1151301", "1150000", "1150431", "115121", "11512170",
                    "１１５１２１７", "115121a", "1151217\n", " 1151217", "",
                    "-151217", "١١٥١٢١٧"]:
            with self.subTest(d=bad):
                self.reject_rows([make_row(date=bad)], "report_date_invalid")

    def test_period_valid_boundaries(self):
        res = self.parse(doc([make_row(period="99912", date="1151217")]), period="2910-12")
        self.assertEqual(res["observations"][0]["source_period_month"], "2910-12")
        res = self.parse(doc([make_row(period="00101")]), period="1912-01")
        self.assertEqual(res["observations"][0]["source_period_month"], "1912-01")

    def test_period_invalid(self):
        for bad in ["00011", "11500", "11513", "1151", "115111", "１１５１１",
                    "11511\n", "", "abcde", " 1511", "-1511"]:
            with self.subTest(p=bad):
                self.reject_rows([make_row(period=bad)], "period_invalid")

    def test_december_with_january_report_date(self):
        res = self.parse(doc([make_row(period="11512", date="1160110")]), period="2026-12")
        o = res["observations"][0]
        self.assertEqual(o["source_period_month"], "2026-12")
        self.assertEqual(o["report_date_iso"], "2027-01-10")

    def test_report_date_before_period_allowed(self):
        res = self.parse(doc([make_row(date="1100101")]))
        self.assertEqual(res["observations"][0]["report_date_iso"], "2021-01-01")

    def test_period_mismatch(self):
        self.reject_rows([make_row()], "period_mismatch", period="2026-12")
        self.reject_rows([make_row(), make_row("0051", period="11510")],
                         "period_mismatch")

    def test_mixed_report_dates_counted(self):
        rows = [make_row("0001", date="1151217"), make_row("0002", date="1151218"),
                make_row("0003", date="1151217"), make_row("0004", date="1160110")]
        self.assertEqual(self.parse(doc(rows))["summary"]["report_date_counts"],
                         {"2026-12-17": 2, "2026-12-18": 1, "2027-01-10": 1})


class CodeAndDuplicateTests(Base):
    def test_leading_zero_preserved(self):
        res = self.parse(doc([make_row("0050"), make_row("0000")]))
        self.assertEqual([o["company_code_raw"] for o in res["observations"]], ["0050", "0000"])

    def test_code_invalid(self):
        for bad in ["50", "00A1", " 0050", "0050 ", "０５００", "12345", "0050\n",
                    "", "005", "ab12", "٠٠٥٠"]:
            with self.subTest(code=bad):
                self.reject_rows([make_row(bad)], "company_code_invalid")

    def test_code_non_string_types(self):
        for text, code in [('50', "json_numeric_token"), ('null', "cell_not_string"),
                           ('true', "cell_not_string"), ('["0050"]', "cell_not_string"),
                           ('{"a":"b"}', "cell_not_string")]:
            with self.subTest(v=text):
                row = json.dumps(make_row(over={"公司代號": "CODE"}), ensure_ascii=False)
                row = row.replace('"CODE"', text)
                self.reject(("[" + row + "]").encode("utf-8"), code)

    def test_duplicate_identical_rejected(self):
        self.reject_rows([make_row("0050"), make_row("0050")], "duplicate_company_period")

    def test_duplicate_conflicting_rejected(self):
        self.reject_rows([make_row("0050", rev="1"), make_row("0050", rev="2")],
                         "duplicate_company_period")

    def test_distinct_companies_ok(self):
        self.assertEqual(self.parse(doc([make_row("0050"), make_row("0051")]))["summary"]["rows"], 2)

    def test_same_code_across_markets_independent(self):
        raw = doc([make_row("0050")])
        a = self.parse(raw, market="twse")
        b = self.parse(raw, market="tpex")
        self.assertEqual(a["observations"][0]["market"], "twse")
        self.assertEqual(b["observations"][0]["market"], "tpex")

    def test_no_partial_output_on_late_failure(self):
        rows = [make_row("0001"), make_row("0002"), make_row("0003", rev="bad")]
        self.reject_rows(rows, "monthly_revenue_invalid")


class ArgumentTypeTests(Base):
    def setUp(self):
        self.raw = doc([make_row()])
        self.h = sha(self.raw)

    def bad(self, raw=DEFAULT, h=DEFAULT, market="twse", period=PERIOD):
        with self.assertRaises(rj.ParserFailure) as cm:
            rj.parse_response(self.raw if raw is DEFAULT else raw,
                              self.h if h is DEFAULT else h, market, period)
        self.assertEqual(cm.exception.code, "invalid_argument")
        self.assertEqual(cm.exception.stage, "argument")

    def test_raw_types(self):
        class B(bytes):
            pass
        for v in [bytearray(self.raw), B(self.raw), self.raw.decode("utf-8"),
                  memoryview(self.raw), None]:
            with self.subTest(t=type(v).__name__):
                self.bad(raw=v)

    def test_hash_forms(self):
        class S(str):
            pass
        for v in [self.h.upper(), self.h[:63], self.h + "0", S(self.h), None,
                  self.h[:-1] + "g", self.h + "\n", b"0" * 64]:
            with self.subTest(h=repr(v)[:20]):
                self.bad(h=v)

    def test_market_forms(self):
        class S(str):
            pass
        for v in ["TWSE", "twse ", "", "otc", None, S("twse"), b"twse"]:
            with self.subTest(m=repr(v)):
                self.bad(market=v)

    def test_period_forms(self):
        class S(str):
            pass
        for v in ["2026-1", "0000-01", "2026-13", "2026-00", "2026-11\n",
                  "２０２６-11", "2026/11", "202611", "2026-011", None, S(PERIOD)]:
            with self.subTest(p=repr(v)):
                self.bad(period=v)

    def test_period_year_bounds_accepted_as_argument(self):
        for p in ("0001-01", "9999-12"):
            with self.assertRaises(rj.ParserFailure) as cm:
                rj.parse_response(self.raw, self.h, "twse", p)
            self.assertEqual(cm.exception.code, "period_mismatch")

    def test_args_validated_before_hash_or_decode(self):
        with mock.patch("revenue_json.hashlib.sha256", side_effect=AssertionError):
            with mock.patch("revenue_json.json.loads", side_effect=AssertionError):
                self.bad(market="nope")
                self.bad(period="bad")
                self.bad(h="bad")

    def test_no_default_arguments(self):
        with self.assertRaises(TypeError):
            rj.parse_response(self.raw)
        with self.assertRaises(TypeError):
            rj.parse_response(self.raw, self.h, "twse")
        with self.assertRaises(TypeError):
            rj.inspect_file("x", self.h, "twse")


class LimitTests(Base):
    def test_empty_input(self):
        self.reject(b"", "input_empty")

    def test_empty_array(self):
        self.reject(b"[]", "array_empty")
        self.reject(b" [ ] ", "array_empty")

    def test_body_limit_inclusive_and_exclusive(self):
        body = doc([make_row()])
        padded = body + b" " * (rj.MAX_BODY_BYTES - len(body))
        self.assertEqual(len(padded), 8388608)
        res = self.parse(padded)
        self.assertEqual(res["body_bytes"], 8388608)
        with self.assertRaises(rj.ParserFailure) as cm:
            rj.parse_response(padded + b" ", "0" * 64, "twse", PERIOD)
        self.assertEqual(cm.exception.code, "input_too_large")

    def test_row_limit_constants(self):
        self.assertEqual(rj.MAX_ROWS, 20000)
        self.assertEqual(rj.MAX_BODY_BYTES, 8 * 1024 * 1024)
        self.assertEqual(rj.MAX_STRING_BYTES, 16 * 1024)
        self.assertEqual(rj.MAX_AMOUNT_DIGITS, 64)

    def test_row_count_checked_before_row_contents(self):
        # 20000 empty objects pass the count check and then fail structurally;
        # 20001 fail on the count itself, before any row/duplicate work.
        self.reject(b"[" + b",".join([b"{}"] * 20000) + b"]", "key_mismatch")
        self.reject(b"[" + b",".join([b"{}"] * 20001) + b"]", "too_many_rows")

    def test_many_valid_unique_rows(self):
        rows = [make_row("%04d" % i) for i in range(2000)]
        res = self.parse(doc(rows))
        self.assertEqual(res["summary"]["rows"], 2000)
        self.assertEqual(res["observations"][1999]["row_index"], 1999)

    def test_string_limit_ascii(self):
        ok = self.parse(doc([make_row(over={"備註": "a" * 16384})]))
        self.assertEqual(len(ok["observations"][0]["raw"]["備註"]), 16384)
        self.reject_rows([make_row(over={"備註": "a" * 16385})], "string_too_long")

    def test_string_limit_multibyte_boundary(self):
        s_ok = "中" * 5461 + "a"      # 16384 bytes
        s_bad = "中" * 5462           # 16386 bytes, 5462 chars
        s_bad2 = "中" * 5461 + "éa"  # 16386 bytes with only 5463 chars
        self.assertEqual(len(s_ok.encode()), 16384)
        self.parse(doc([make_row(over={"備註": s_ok})]))
        self.reject_rows([make_row(over={"備註": s_bad})], "string_too_long")
        self.reject_rows([make_row(over={"備註": s_bad2})], "string_too_long")

    def test_string_limit_applies_to_every_cell(self):
        self.reject_rows([make_row(over={"公司名稱": "x" * 16385})], "string_too_long")


class JsonAndStructureTests(Base):
    def test_duplicate_keys(self):
        self.reject(b'[{"a":"x","a":"y"}]', "json_duplicate_key")
        row = json.dumps(make_row(), ensure_ascii=False)
        dup = row[:-1] + ', "公司代號": "0051"}'
        self.reject(("[" + dup + "]").encode("utf-8"), "json_duplicate_key")
        self.reject(b'[{"k":{"a":"x","a":"y"}}]', "json_duplicate_key")
        self.reject(b'{"a":"x","a":"y"}', "json_duplicate_key")

    def test_nonfinite(self):
        for t in [b"[NaN]", b"[Infinity]", b"[-Infinity]"]:
            with self.subTest(t=t):
                self.reject(t, "json_nonfinite")

    def test_numeric_tokens_rejected_directly(self):
        for t in [b"[1]", b"[-0]", b"[1.5]", b"[1e999]", b"[1E-999]",
                  b"[" + b"9" * 5000 + b"]", b'[{"a":1}]', b"[0]"]:
            with self.subTest(t=t[:20]):
                self.reject(t, "json_numeric_token")

    def test_trailing_and_invalid_json(self):
        for t in [b"[{}] x", b"[{}][{}]", b"[{}],", b"", b"  ", b"[", b"[{]",
                  b"[{'a':'b'}]", b'["a",]', b'["a\tb"]', b"nul"]:
            if not t:
                continue
            with self.subTest(t=t):
                self.reject(t, "json_invalid")

    def test_deep_nesting(self):
        self.reject(b"[" * 100000 + b"]" * 100000, "json_too_deep")
        self.reject(b"[" * 100000, "json_too_deep")

    def test_bom(self):
        self.reject(b"\xef\xbb\xbf" + doc([make_row()]), "bom_present")

    def test_invalid_utf8(self):
        for t in [b'["\xff"]', b'["\xed\xa0\x80"]', b'["\xc0\x80"]', b'["\xe4\xb8"]']:
            with self.subTest(t=t):
                self.reject(t, "utf8_invalid")

    def test_utf16_like_rejected(self):
        self.reject(doc([make_row()]).decode("utf-8").encode("utf-16"), "utf8_invalid")

    def test_unpaired_surrogate_escapes(self):
        base = json.dumps([make_row(over={"備註": "NOTE"})])
        for esc in ["\\ud800", "\\udc00", "\\ud800a", "\\ude00\\ud83d"]:
            with self.subTest(esc=esc):
                self.reject(base.replace('"NOTE"', '"' + esc + '"').encode("utf-8"),
                            "json_surrogate")

    def test_surrogate_key(self):
        self.reject(b'[{"\\ud800":"x"}]', "json_surrogate")

    def test_top_level_not_array(self):
        for t in [b'{"a":"b"}', b'"x"', b"null", b"true"]:
            with self.subTest(t=t):
                self.reject(t, "top_level_not_array")

    def test_row_not_object(self):
        for t in [b'["x"]', b"[[]]", b"[null]", b"[true]"]:
            with self.subTest(t=t):
                self.reject(t, "row_not_object")

    def test_key_drift(self):
        missing = make_row()
        del missing["備註"]
        extra = make_row()
        extra["額外"] = "x"
        renamed = make_row()
        renamed["備註2"] = renamed.pop("備註")
        wide = make_row()
        wide["營業收入-當月營收 "] = wide.pop("營業收入-當月營收")
        fullwidth = make_row()
        fullwidth["營業收入-上月比較增減（%）"] = fullwidth.pop("營業收入-上月比較增減(%)")
        for name, row in [("missing", missing), ("extra", extra), ("renamed", renamed),
                          ("space", wide), ("fullwidth", fullwidth), ("empty", {})]:
            with self.subTest(name=name):
                self.reject_rows([row], "key_mismatch")

    def test_key_drift_in_later_row(self):
        bad = make_row("0051")
        del bad["備註"]
        self.reject_rows([make_row("0050"), bad], "key_mismatch")

    def test_non_string_cells(self):
        for value, code in [("null", "cell_not_string"), ("true", "cell_not_string"),
                            ("false", "cell_not_string"), ("[]", "cell_not_string"),
                            ('["a"]', "cell_not_string"), ("{}", "cell_not_string"),
                            ("5", "json_numeric_token"), ("5.5", "json_numeric_token")]:
            with self.subTest(v=value):
                row = json.dumps(make_row(over={"備註": "NOTE"}), ensure_ascii=False)
                row = row.replace('"NOTE"', value)
                self.reject(("[" + row + "]").encode("utf-8"), code)

    def test_structural_errors_before_semantic_errors(self):
        bad_sem = make_row("0050", rev="bad")
        bad_struct = make_row("0051")
        del bad_struct["備註"]
        self.reject_rows([bad_sem, bad_struct], "key_mismatch")

    def test_hash_checked_before_decode_or_json(self):
        with mock.patch("revenue_json.json.loads", side_effect=AssertionError):
            with self.assertRaises(rj.ParserFailure) as cm:
                rj.parse_response(b"\xef\xbb\xbf\xff[", "0" * 64, "twse", PERIOD)
        self.assertEqual(cm.exception.code, "hash_mismatch")
        self.assertEqual(cm.exception.stage, "hash")

    def test_hash_mismatch_for_valid_doc(self):
        raw = doc([make_row()])
        with self.assertRaises(rj.ParserFailure) as cm:
            rj.parse_response(raw, "0" * 64, "twse", PERIOD)
        self.assertEqual(cm.exception.code, "hash_mismatch")

    def test_no_dangerous_loads(self):
        with mock.patch("revenue_json.json.loads", wraps=json.loads) as m:
            self.parse(doc([make_row()]))
        kwargs = m.call_args.kwargs
        self.assertIn("parse_int", kwargs)
        self.assertIn("parse_float", kwargs)
        self.assertIn("parse_constant", kwargs)
        self.assertIn("object_pairs_hook", kwargs)

    def test_library_does_not_swallow_assertions(self):
        with mock.patch("revenue_json.json.loads", side_effect=AssertionError("x")):
            with self.assertRaises(AssertionError):
                self.parse(doc([make_row()]))


class FileTests(Base):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = doc([make_row("0050", rev="-5"), make_row("1101", rev="0")])
        self.path = os.path.join(self.tmp.name, "body.json")
        with open(self.path, "wb") as f:
            f.write(self.raw)
        self.h = sha(self.raw)

    def inspect(self, path=None, h=None, market="twse", period=PERIOD):
        return rj.inspect_file(self.path if path is None else path,
                               self.h if h is None else h, market, period)

    def expect(self, code, **kw):
        with self.assertRaises(rj.ParserFailure) as cm:
            self.inspect(**kw)
        self.assertEqual(cm.exception.code, code)

    def test_equals_parse_response_and_file_unchanged(self):
        before = os.stat(self.path)
        self.assertEqual(self.inspect(), self.parse(self.raw))
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), self.raw)
        after = os.stat(self.path)
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        self.assertEqual(sorted(os.listdir(self.tmp.name)), ["body.json"])

    def test_opened_once_with_safe_flags_and_closed(self):
        real_open, real_close = os.open, os.close
        opened, closed = [], []

        def fake_open(p, flags, *a, **k):
            fd = real_open(p, flags, *a, **k)
            opened.append((p, flags, fd))
            return fd

        def fake_close(fd):
            closed.append(fd)
            return real_close(fd)

        with mock.patch("os.open", fake_open), mock.patch("os.close", fake_close):
            self.inspect()
        self.assertEqual(len(opened), 1)
        path, flags, fd = opened[0]
        self.assertEqual(path, self.path)
        self.assertTrue(flags & os.O_NOFOLLOW)
        self.assertTrue(flags & os.O_NONBLOCK)
        banned = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        self.assertEqual(flags & banned, 0)
        self.assertEqual(closed, [fd])

    def test_fd_closed_on_all_failure_paths(self):
        real_open, real_close = os.open, os.close
        opened, closed = [], []

        def fake_open(p, flags, *a, **k):
            fd = real_open(p, flags, *a, **k)
            opened.append(fd)
            return fd

        def fake_close(fd):
            closed.append(fd)
            return real_close(fd)

        with mock.patch("os.open", fake_open), mock.patch("os.close", fake_close):
            self.expect("hash_mismatch", h="0" * 64)           # after read
            self.expect("input_not_regular", path=self.tmp.name)  # directory
            with mock.patch("os.read", side_effect=OSError):
                self.expect("input_unreadable")
        self.assertEqual(opened, closed)
        self.assertEqual(len(opened), 3)

    def test_hash_before_decode(self):
        bad = os.path.join(self.tmp.name, "bad.json")
        with open(bad, "wb") as f:
            f.write(b"\xef\xbb\xbf\xff\xfe[")
        self.expect("hash_mismatch", path=bad, h="1" * 64)

    def test_symlink_rejected(self):
        link = os.path.join(self.tmp.name, "link.json")
        os.symlink(self.path, link)
        self.expect("input_not_regular", path=link)

    def test_directory_rejected(self):
        self.expect("input_not_regular", path=self.tmp.name)

    def test_fifo_rejected_without_blocking(self):
        fifo = os.path.join(self.tmp.name, "pipe")
        os.mkfifo(fifo)

        def on_alarm(signum, frame):
            raise AssertionError("open on FIFO blocked")

        old = signal.signal(signal.SIGALRM, on_alarm)
        signal.alarm(5)
        try:
            self.expect("input_not_regular", path=fifo)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_missing_and_unreadable(self):
        self.expect("input_unreadable", path=os.path.join(self.tmp.name, "nope.json"))
        with mock.patch("os.open", side_effect=PermissionError):
            self.expect("input_unreadable")

    def test_empty_file(self):
        empty = os.path.join(self.tmp.name, "empty.json")
        open(empty, "wb").close()
        self.expect("input_empty", path=empty, h=sha(b""))

    def test_oversize_file_rejected_before_read(self):
        big = os.path.join(self.tmp.name, "big.json")
        with open(big, "wb") as f:
            f.truncate(rj.MAX_BODY_BYTES + 1)  # sparse
        with mock.patch("os.read", side_effect=AssertionError):
            self.expect("input_too_large", path=big, h="0" * 64)

    def test_growth_during_read_bounded(self):
        calls = []

        def fake_read(fd, n):
            calls.append(n)
            return b" " * n

        with mock.patch("os.read", fake_read):
            self.expect("input_too_large", h="0" * 64)
        self.assertTrue(all(n <= (1 << 20) for n in calls))
        self.assertEqual(sum(calls), rj.MAX_BODY_BYTES + 1)

    def test_path_validation_before_io(self):
        class P(str):
            pass
        with mock.patch("os.open", side_effect=AssertionError):
            for p in ["", "a\x00b", b"x", None, P("x"), "\ud800", 5]:
                with self.subTest(p=repr(p)):
                    with self.assertRaises(rj.ParserFailure) as cm:
                        rj.inspect_file(p, self.h, "twse", PERIOD)
                    self.assertEqual(cm.exception.code, "invalid_argument")
            with self.assertRaises(rj.ParserFailure) as cm:
                rj.inspect_file(self.path, self.h, "nope", PERIOD)
            self.assertEqual(cm.exception.code, "invalid_argument")

    def test_nonempty_basename_not_constrained(self):
        odd = os.path.join(self.tmp.name, "weird name .txt")
        with open(odd, "wb") as f:
            f.write(self.raw)
        self.assertEqual(self.inspect(path=odd)["summary"]["rows"], 2)


class CliTests(Base):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = doc([make_row("0050", rev="-5"), make_row("1101", rev="0")])
        self.path = os.path.join(self.tmp.name, "SECRETNAME.json")
        with open(self.path, "wb") as f:
            f.write(self.raw)
        self.h = sha(self.raw)
        self.argv = ["inspect", "--input", self.path, "--expected-sha256", self.h,
                     "--market", "twse", "--expected-period", PERIOD]

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rj.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def assert_error(self, err, stage, code, command="inspect"):
        self.assertTrue(err.endswith("\n"))
        self.assertEqual(err.count("\n"), 1)
        payload = json.loads(err)
        self.assertEqual(payload, {"schema": "revenue-observation-error/1",
                                   "command": command, "status": "error",
                                   "stage": stage, "code": code})

    def test_success_output_format(self):
        rc, out, err = self.run_cli(self.argv)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.endswith("\n"))
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(out.isascii())
        data = json.loads(out)
        self.assertEqual(out, json.dumps(data, ensure_ascii=True, allow_nan=False,
                                         sort_keys=True, separators=(",", ":")) + "\n")
        self.assertEqual(data, json.loads(json.dumps(self.parse(self.raw))))
        self.assertNotIn(", ", out.replace("\\u", ""))

    def test_tuple_argv_accepted(self):
        rc, out, _ = self.run_cli(tuple(self.argv))
        self.assertEqual(rc, 0)

    def test_argv_none_uses_sys_argv(self):
        with mock.patch("sys.argv", ["prog"] + self.argv):
            rc, out, err = self.run_cli(None)
        self.assertEqual(rc, 0)

    def test_help_reads_no_input(self):
        with mock.patch("os.open", side_effect=AssertionError):
            rc, out, err = self.run_cli(["--help"])
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("inspect", out)
        self.assertIn("--expected-period", out)

    def test_invalid_args_before_io(self):
        cases = {
            "none": [],
            "wrong_command": ["scan"],
            "bare_inspect": ["inspect"],
            "help_extra": ["--help", "x"],
            "short_help": ["-h"],
            "inspect_help": ["inspect", "--help"],
            "missing_option": self.argv[:-2],
            "extra_positional": self.argv + ["x"],
            "missing_value": self.argv[:-1],
            "duplicate": self.argv[:-2] + ["--market", "twse"],
            "equals": ["inspect", f"--input={self.path}"] + self.argv[3:],
            "abbrev": ["inspect", "--inp", self.path] + self.argv[3:],
            "unknown": self.argv + ["--extra", "x"],
            "bad_hash": self.argv[:4] + ["ABC"] + self.argv[5:],
            "bad_market": self.argv[:6] + ["TWSE"] + self.argv[7:],
            "bad_period": self.argv[:-1] + ["2026-13"],
            "empty_path": ["inspect", "--input", ""] + self.argv[3:],
            "nul_path": ["inspect", "--input", "a\x00b"] + self.argv[3:],
            "non_str": ["inspect", 5],
        }
        with mock.patch("os.open", side_effect=AssertionError):
            for name, argv in cases.items():
                with self.subTest(name=name):
                    rc, out, err = self.run_cli(argv)
                    self.assertEqual((rc, out), (2, ""))
                    # main validates all argv items are exact str before
                    # deriving the command; otherwise command is null.
                    all_str = all(type(a) is str for a in argv)
                    command = "inspect" if all_str and argv[:1] == ["inspect"] else None
                    self.assert_error(err, "argument", "invalid_argument", command)

    def test_argv_wrong_container(self):
        rc, out, err = self.run_cli("inspect")
        self.assertEqual((rc, out), (2, ""))
        self.assert_error(err, "argument", "invalid_argument", None)

    def test_validation_failure_no_stdout(self):
        argv = list(self.argv)
        argv[4] = "0" * 64
        rc, out, err = self.run_cli(argv)
        self.assertEqual((rc, out), (2, ""))
        self.assert_error(err, "hash", "hash_mismatch")

    def test_each_failure_class_exit_two(self):
        for row, code in [(make_row(rev="x"), "monthly_revenue_invalid"),
                          (make_row(date="1150229"), "report_date_invalid"),
                          (make_row(period="11510"), "period_mismatch"),
                          (make_row(code="x"), "company_code_invalid")]:
            raw = doc([row])
            with open(self.path, "wb") as f:
                f.write(raw)
            argv = list(self.argv)
            argv[4] = sha(raw)
            rc, out, err = self.run_cli(argv)
            self.assertEqual((rc, out), (2, ""))
            self.assert_error(err, rj.ERRORS[code], code)

    def test_redaction_of_input_content_and_path(self):
        raw = doc([make_row(code="SECRETCODE", over={"公司名稱": "SECRETCO"})])
        with open(self.path, "wb") as f:
            f.write(raw)
        argv = list(self.argv)
        argv[4] = sha(raw)
        rc, out, err = self.run_cli(argv)
        self.assertEqual(rc, 2)
        for secret in ("SECRET", self.tmp.name, "公司"):
            self.assertNotIn(secret, err)
            self.assertNotIn(secret, out)

    def test_unexpected_exception_sanitized(self):
        with mock.patch("revenue_json.inspect_file",
                        side_effect=RuntimeError("SECRET /tmp/x")):
            rc, out, err = self.run_cli(self.argv)
        self.assertEqual((rc, out), (4, ""))
        self.assert_error(err, "internal", "unexpected")
        self.assertNotIn("SECRET", err)

    def test_injected_bad_parser_failure_labels_sanitized(self):
        for exc in [rj.ParserFailure("evil SECRET", "bad SECRET"),
                    rj.ParserFailure("hash", "json_invalid"),
                    rj.ParserFailure("json", "SECRET")]:
            with self.subTest(exc=str(exc)):
                with mock.patch("revenue_json.inspect_file", side_effect=exc):
                    rc, out, err = self.run_cli(self.argv)
                self.assertEqual((rc, out), (4, ""))
                self.assert_error(err, "internal", "unexpected")
                self.assertNotIn("SECRET", err)

    def test_parser_failure_subclass_with_message_not_leaked(self):
        class Evil(rj.ParserFailure):
            def __str__(self):
                return "SECRET"
        with mock.patch("revenue_json.inspect_file",
                        side_effect=Evil("hash", "hash_mismatch")):
            rc, out, err = self.run_cli(self.argv)
        self.assertEqual(rc, 2)
        self.assert_error(err, "hash", "hash_mismatch")

    def test_keyboard_interrupt(self):
        with mock.patch("revenue_json.inspect_file", side_effect=KeyboardInterrupt):
            rc, out, err = self.run_cli(self.argv)
        self.assertEqual((rc, out), (130, ""))
        self.assert_error(err, "internal", "interrupted")

    def test_library_propagates_keyboard_interrupt(self):
        with mock.patch("revenue_json.json.loads", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.parse(self.raw)

    def test_output_failure_fixed_label(self):
        class Broken:
            def write(self, text):
                raise OSError("SECRET disk")

            def flush(self):
                pass

        err = io.StringIO()
        with mock.patch("sys.stdout", Broken()), mock.patch("sys.stderr", err):
            rc = rj.main(self.argv)
        self.assertEqual(rc, 4)
        self.assert_error(err.getvalue(), "output", "output_failed")
        self.assertNotIn("SECRET", err.getvalue())

    def test_partial_stdout_then_failure(self):
        class Partial:
            def __init__(self):
                self.parts = []

            def write(self, text):
                self.parts.append(text[:5])
                raise OSError("x")

            def flush(self):
                pass

        out, err = Partial(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = rj.main(self.argv)
        self.assertEqual(rc, 4)
        self.assert_error(err.getvalue(), "output", "output_failed")

    def test_result_fully_built_before_write(self):
        out, err = io.StringIO(), io.StringIO()
        real_dumps = json.dumps
        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("SECRET")
            return real_dumps(*a, **k)

        with mock.patch("revenue_json.json.dumps", flaky):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = rj.main(self.argv)
        self.assertEqual((rc, out.getvalue()), (4, ""))
        self.assertNotIn("SECRET", err.getvalue())

    def test_stderr_failure_does_not_change_exit(self):
        class Broken:
            def write(self, text):
                raise OSError

            def flush(self):
                pass

        with mock.patch("sys.stderr", Broken()), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(rj.main(["bogus"]), 2)


class StaticContractTests(unittest.TestCase):
    def test_imports_stdlib_only_and_no_env_net_clock(self):
        with open(os.path.join(HERE, "revenue_json.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imported = set()
        attrs = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
            elif isinstance(node, ast.Attribute):
                attrs.add(node.attr)
        self.assertEqual(imported, {"datetime", "errno", "hashlib", "json", "os",
                                    "re", "stat", "sys"})
        for banned in ("environ", "getenv", "putenv", "urandom", "today", "now",
                       "utcnow", "time", "system", "popen", "write_text",
                       "O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "unlink",
                       "remove", "rename", "mkdir"):
            self.assertNotIn(banned, attrs)

    def test_dockerfile_contract(self):
        with open(os.path.join(HERE, "Dockerfile"), encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
        self.assertEqual(lines, [
            "FROM python:3.11.16-slim-trixie@sha256:"
            "e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e",
            "COPY revenue_json.py /app/revenue_json.py",
            "WORKDIR /app",
            "USER 1000:1000",
            "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1",
            'ENTRYPOINT ["python", "/app/revenue_json.py"]',
            'CMD ["--help"]',
        ])


if __name__ == "__main__":
    unittest.main()
