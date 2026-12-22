import base64
import csv
import json
import os
import pickle
import tempfile
import unittest
from datetime import date

import pe_archive as pa


def b64(s, proto=4):
    return base64.b64encode(pickle.dumps(s, protocol=proto)).decode()


def twse(roc, rows):
    lines = ["%s年個股日本益比、殖利率及股價淨值比" % roc,
             '"證券代號","證券名稱","收盤價","殖利率(%)","股利年度","本益比","股價淨值比","財報年/季",']
    for code, pe in rows:
        lines.append('"%s","名","1.00","0.00","113","%s","1.00","114/3",' % (code, pe))
    lines.append('"備註:test"')
    return "\n".join(lines)


def tpex(roc, rows):
    lines = ["title", "資料日期:%s" % roc, "產業類別:全部產業",
             "股票代號,公司名稱,本益比,每股股利(註),股利年度,殖利率(%),股價淨值比,財報年/季"]
    for code, pe in rows:
        lines.append("%s,名,%s,0,113,0,1,114/3" % (code, pe))
    lines.append("備註,foo")
    return "\n".join(lines)


UNI = {"0050", "2337", "6488", "1101"}


class PickleTests(unittest.TestCase):
    def test_accepts_plain_string_protocols(self):
        for proto in (2, 4, 5):
            self.assertEqual(pa.decode_payload(b64("héllo", proto)), "héllo")

    def test_rejects_malicious_and_malformed(self):
        bad = [
            b"cos\nsystem\n.",                      # GLOBAL
            pickle.dumps(["a"], protocol=4),         # list
            pickle.dumps(5, protocol=4),             # not a string
            pickle.dumps("a", protocol=0),           # text opcode, not allowed
            pickle.dumps("a", protocol=4) + b"x",    # extra bytes
            pickle.dumps("a", protocol=4)[:-1],      # no STOP
            pickle.dumps("ab", protocol=4).replace(b"\x8c\x02ab", b"\x8c\x09ab"),
            b"",
        ]
        for raw in bad:
            with self.assertRaises(pa.ResponseError, msg=repr(raw)):
                pa.decode_payload(base64.b64encode(raw).decode())
        with self.assertRaises(pa.ResponseError):
            pa.decode_payload("***not base64***")


class ParseTests(unittest.TestCase):
    def test_date_validation(self):
        d = date(2025, 12, 10)
        out = pa.parse_twse(twse("114年12月10日", [("2337", "-")]), d, UNI)
        self.assertEqual(out["2337"], ("marker", "-"))
        with self.assertRaises(pa.ResponseError):
            pa.parse_twse(twse("114年12月11日", [("2337", "5")]), d, UNI)
        with self.assertRaises(pa.ResponseError):
            pa.parse_tpex(tpex("114/12/11", [("6488", "5")]), d, UNI)
        with self.assertRaises(pa.ResponseError):
            pa.parse_twse(twse("114年02月30日", []), d, UNI)

    def test_source_classification(self):
        for t in ("", "-", "--", "N/A", "NaN", "0", "-3"):
            self.assertEqual(pa.classify_source(t)[0], "marker", t)
        self.assertEqual(pa.classify_source("12.5"), ("num", "12.5"))
        self.assertEqual(pa.classify_source("abc")[0], "unknown")

    def test_leading_zero_kept_and_universe_filter(self):
        out = pa.parse_twse(twse("114年12月10日", [("0050", "20.1"), ("9999", "1")]),
                            date(2025, 12, 10), UNI)
        self.assertEqual(list(out), ["0050"])

    def test_duplicate_conflict(self):
        out = pa.parse_twse(twse("114年12月10日", [("2337", "5"), ("2337", "6")]),
                            date(2025, 12, 10), UNI)
        self.assertEqual(out["2337"][0], "conflict")


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.addCleanup(self.tmp.cleanup)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write_archive(self, rows):
        with open(self.path("a.csv"), "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)

    def run_audit(self, prices, name="out"):
        with open(self.path("p.csv"), "w", encoding="utf-8", newline="") as f:
            f.write("stock_id,date,open,close,high,low,volume,pe,pn,dy\n")
            for sid, ds, pe in prices:
                f.write("%s,%s,1,1,1,1,1,%s,\\N,\\N\n" % (sid, ds, pe))
        with open(self.path("u.csv"), "w") as f:
            f.write(",".join(sorted(UNI)) + "\n")
        out = self.path(name)
        return pa.audit(self.path("a.csv"), self.path("p.csv"), self.path("u.csv"), out), out

    def read(self, out, name):
        with open(os.path.join(out, name), encoding="utf-8", newline="") as f:
            return list(csv.reader(f))

    def test_preserves_existing_and_markers(self):
        tw = twse("114年12月10日", [("2337", "10.00"), ("0050", "-"), ("1101", "abc")])
        tp = tpex("114/12/10", [("6488", "8.5")])
        self.write_archive([
            ["2025-12-10", "t", b64(tw), b64(tp)],
            ["2025-12-11", "f", "", ""],
        ])
        prices = [
            ("2337", "2025-12-10", "\\N"),   # candidate
            ("0050", "2025-12-10", "\\N"),   # source marker -> no patch
            ("1101", "2025-12-10", "\\N"),   # source nonnumeric -> no patch
            ("6488", "2025-12-10", "9.0"),   # mismatch, not overwritten
            ("2337", "2025-12-11", "\\N"),   # no source
            ("9999", "2025-12-10", "\\N"),   # outside universe
            ("2337", "2027-01-01", "\\N"),   # outside bounds
        ]
        summary, out = self.run_audit(prices)
        self.assertEqual(self.read(out, "candidates.csv")[1:],
                         [["2337", "2025-12-10", "\\N", "10.00", "TWSE"]])
        self.assertEqual(self.read(out, "mismatches.csv")[1:],
                         [["6488", "2025-12-10", "9.0", "8.5", "TPEX"]])
        cov = summary["coverage"]
        self.assertEqual((cov["candidate"], cov["mismatch"], cov["source_marker"],
                          cov["source_nonnumeric"], cov["no_source"]), (1, 1, 1, 1, 1))
        self.assertEqual(cov["no_trading_row"], 0)
        with open(os.path.join(out, "summary.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["price_rows_scanned"], 5)

    def test_existing_number_and_db_marker_never_candidates(self):
        tw = twse("114年12月10日", [("2337", "10.00"), ("0050", "7")])
        self.write_archive([["2025-12-10", "t", b64(tw), b64(tpex("114/12/10", []))]])
        summary, out = self.run_audit([("2337", "2025-12-10", "10.0"),
                                       ("0050", "2025-12-10", "-")])
        self.assertEqual(self.read(out, "candidates.csv")[1:], [])
        self.assertEqual(self.read(out, "mismatches.csv")[1:], [])
        self.assertEqual(summary["coverage"]["match"], 1)
        self.assertEqual(summary["coverage"]["db_nonnumeric_preserved"], 1)

    def test_no_trading_row_and_rejected_response(self):
        tw = twse("114年12月10日", [("2337", "10")])
        bad_tp = tpex("114/12/09", [("6488", "8")])  # wrong date -> rejected
        self.write_archive([["2025-12-10", "t", b64(tw), b64(bad_tp)]])
        summary, out = self.run_audit([("6488", "2025-12-10", "\\N")])
        self.assertEqual(summary["coverage"]["no_trading_row"], 1)
        self.assertEqual(summary["coverage"]["no_source"], 1)
        self.assertEqual(len(summary["rejected_responses"]), 1)
        self.assertEqual(self.read(out, "candidates.csv")[1:], [])

    def test_archive_rejections(self):
        dup = [["2025-12-10", "f", "", ""], ["2025-12-10", "f", "", ""]]
        self.write_archive(dup)
        with self.assertRaises(pa.ArchiveError):
            self.run_audit([])
        self.write_archive([["2023-12-14", "f", "", ""]])
        with self.assertRaises(pa.ArchiveError):
            self.run_audit([], name="out2")
        self.write_archive([["2025-13-40", "f", "", ""]])
        with self.assertRaises(pa.ArchiveError):
            self.run_audit([], name="out3")

    def test_output_dir_must_be_new(self):
        self.write_archive([])
        os.mkdir(self.path("exists"))
        with self.assertRaises(FileExistsError):
            self.run_audit([], name="exists")


if __name__ == "__main__":
    unittest.main()
