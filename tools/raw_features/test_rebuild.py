"""Tests for rebuild.py (unittest; also runnable with pytest). NOT executed by the author."""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rebuild  # noqa: E402

NAN = float("nan")
HEADER = "stock_id,date,open,close,high,low,volume,pe,pn,dy"
SPEC_FEATURES = ["acc5", "acc10", "acc20", "acc60", "acc120", "acc240",
                 "bias5", "bias10", "bias20", "bias60", "bias120", "bias240",
                 "rsv", "rsv10", "rsv20", "rsv60", "rsv120", "rsv240"]


def r(sid, day, close="1", open_="1", pe="1"):
    return f"{sid},{day},{open_},{close},1,1,1,{pe},1,1"


def csv_text(lines):
    return "\n".join([HEADER, *lines]) + "\n"


def rows_csv(rows):
    return csv_text([r(s, d, c) for s, d, c in rows])


def load(text):
    fh = io.BytesIO(text.encode("utf-8"))
    _, scan = rebuild.hash_and_scan(fh)
    return rebuild.parse_prices(fh, scan)


def request(**kw):
    req = {"schema": "price-feature-request/1", "start_date": "2023-09-01",
           "mode": "ascending", "selected_stocks": ["Y", "X"],
           "sample_dates": ["2023-08-01", "2023-09-06", "2023-09-30"],
           "claims": {"point_in_time_verified": False, "cache_provenance_verified": False}}
    req.update(kw)
    return req


def days_of(frame):
    return frame.index.strftime("%Y-%m-%d").tolist()


def col(matrix, name):
    return matrix[:, SPEC_FEATURES.index(name)]


def ref_feature(c, name):
    """Independent row-by-row reference (ascending time order)."""
    kind = name.rstrip("0123456789")
    n = int(name[len(kind):] or 5)
    out = []
    for i in range(len(c)):
        if kind == "acc":
            out.append(c[i - n] / (c[i - 2 * n] + c[i]) * 2 if i >= 2 * n else NAN)
            continue
        w = c[max(0, i - n + 1): i + 1]
        if kind == "bias":
            out.append(c[i] / (sum(w) / len(w)))
        else:
            lo, hi = min(w), max(w)
            out.append((c[i] - lo) / (hi - lo) if hi != lo else NAN)
    return out


# Sparse multi-stock snapshot: 1101 has data only before start_date.
UNION_ROWS = [
    ("0050", "2023-09-08", "11"), ("0050", "2023-09-05", "10"), ("0050", "2023-08-31", "9"),
    ("1101", "2023-08-30", "50"),
    ("2330", "2023-09-07", "21"), ("2330", "2023-09-06", "NaN"), ("2330", "2023-09-04", "20"),
]
# CLI dataset: Z is never selected and only has pre-start data.
SAMPLE_ROWS = [
    ("X", "2023-09-07", "15"), ("X", "2023-09-05", "12"), ("X", "2023-09-01", "10"),
    ("Y", "2023-09-07", "6"), ("Y", "2023-09-01", "5"),
    ("Z", "2023-08-31", "1"),
]


class CloseFrameTests(unittest.TestCase):
    def test_sparse_union_empty_stock_selected_order_ascending(self):
        prices = load(rows_csv(UNION_ROWS))
        self.assertEqual(prices.stock_ids, ("0050", "1101", "2330"))
        frame, diag = rebuild.build_close_frame(prices, "2023-09-01", ["2330", "0050", "1101"],
                                                "ascending")
        self.assertEqual(list(frame.columns), ["2330", "0050", "1101"])
        self.assertEqual((frame.index.name, frame.columns.name), ("date", "stock_id"))
        self.assertEqual(days_of(frame), ["2023-09-04", "2023-09-05", "2023-09-06",
                                          "2023-09-07", "2023-09-08"])
        expected = {"2330": [20, 20, 20, 21, 21],      # in-data NaN is forward filled
                    "0050": [NAN, 10, 10, 10, 11],     # leading gap is NOT filled
                    "1101": [NAN] * 5}                 # empty series kept as all-NaN
        for sid, values in expected.items():
            np.testing.assert_array_equal(frame[sid].to_numpy(), np.array(values, float))
        pre = diag["pre_construction"]
        self.assertEqual((pre["filtered_rows"], pre["series"], pre["empty_series"]), (5, 3, 1))
        self.assertEqual(pre["selected_without_rows"], ["1101"])
        self.assertEqual(diag["sorted"]["index_direction"], "strictly_ascending")

    def test_candidate_legacy_consistent_with_observed_union_order(self):
        prices = load(rows_csv(UNION_ROWS))
        sel = ["2330", "0050", "1101"]
        asc, _ = rebuild.build_close_frame(prices, "2023-09-01", sel, "ascending")
        legacy, diag = rebuild.build_close_frame(prices, "2023-09-01", sel, "candidate_legacy")
        self.assertNotIn("sorted", diag)
        direction = diag["constructed"]["index_direction"]
        self.assertEqual(direction, "strictly_ascending")
        pd.testing.assert_frame_equal(legacy, asc)
        self.assertEqual(diag["sliced"]["rows"], len(legacy))

    def test_single_stock_legacy_stays_descending_and_slice_differs(self):
        prices = load(rows_csv([("0050", "2023-09-08", "3"), ("0050", "2023-09-05", "2"),
                                ("0050", "2023-09-01", "1")]))
        legacy, diag = rebuild.build_close_frame(prices, "2023-09-01", ["0050"],
                                                 "candidate_legacy")
        self.assertEqual(diag["constructed"]["index_direction"], "strictly_descending")
        # Observed pandas 2.2.3 string slicing retains these descending rows.
        # pandas 0.24.2 instead retains only the start date; this tool is not
        # an implementation of that older slicing behaviour.
        self.assertEqual(days_of(legacy), ["2023-09-08", "2023-09-05", "2023-09-01"])
        self.assertEqual(diag["sliced"]["rows"], 3)
        asc, _ = rebuild.build_close_frame(prices, "2023-09-01", ["0050"], "ascending")
        self.assertEqual(days_of(asc), ["2023-09-01", "2023-09-05", "2023-09-08"])

    def test_nonselected_stock_dates_join_the_union(self):
        with_b = load(rows_csv([("A", "2023-09-05", "20"), ("A", "2023-09-01", "10"),
                                ("B", "2023-09-03", "5")]))
        without_b = load(rows_csv([("A", "2023-09-05", "20"), ("A", "2023-09-01", "10")]))
        f1, _ = rebuild.build_close_frame(with_b, "2023-09-01", ["A"], "ascending")
        f2, _ = rebuild.build_close_frame(without_b, "2023-09-01", ["A"], "ascending")
        self.assertEqual(days_of(f1), ["2023-09-01", "2023-09-03", "2023-09-05"])
        m1, _, _ = rebuild.sample_features(f1, ["2023-09-05"])
        m2, _, _ = rebuild.sample_features(f2, ["2023-09-05"])
        self.assertAlmostEqual(col(m1, "bias5")[0], 20 / ((10 + 10 + 20) / 3), places=12)
        self.assertAlmostEqual(col(m2, "bias5")[0], 20 / 15, places=12)

    def test_empty_filtered_frame_rejected(self):
        prices = load(rows_csv([("A", "2023-08-02", "1"), ("B", "2023-08-01", "1")]))
        with self.assertRaises(rebuild.CliError) as cm:
            rebuild.build_close_frame(prices, "2023-09-01", ["A"], "ascending")
        self.assertEqual((cm.exception.code, cm.exception.exit_code), ("empty_filtered_frame", 2))

    def test_missing_selected_stock_rejected(self):
        prices = load(rows_csv(SAMPLE_ROWS))
        with self.assertRaises(rebuild.CliError) as cm:
            rebuild.build_close_frame(prices, "2023-09-01", ["X", "NOPE"], "ascending")
        self.assertEqual(cm.exception.code, "unknown_selected_stock")


class FeatureTests(unittest.TestCase):
    def test_feature_names_match_spec(self):
        self.assertEqual(list(rebuild.FEATURES), SPEC_FEATURES)

    def test_long_nonlinear_series_matches_reference_and_warmup(self):
        n = 600
        days = [(date(2020, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
        c = [100 + 10 * math.sin(i / 7) + 0.05 * i + (i % 13) * 0.3 for i in range(n)]
        prices = load(csv_text([r("2330", days[i], repr(c[i])) for i in reversed(range(n))]))
        frame, _ = rebuild.build_close_frame(prices, days[0], ["2330"], "ascending")
        matrix, keys, _ = rebuild.sample_features(frame, days)
        self.assertEqual(matrix.shape, (n, 18))
        self.assertEqual(keys[:2], [[days[0], "2330"], [days[1], "2330"]])
        for name in SPEC_FEATURES:
            ref = np.array(ref_feature(c, name))
            if name.startswith("bias"):  # rolling mean is an online sum: tolerance
                np.testing.assert_allclose(col(matrix, name), ref, rtol=1e-12, err_msg=name)
            else:                        # same IEEE ops / exact min-max: bit equality
                np.testing.assert_array_equal(col(matrix, name), ref, err_msg=name)

        def first_finite(name):
            return int(np.flatnonzero(np.isfinite(col(matrix, name)))[0])
        self.assertEqual(first_finite("acc240"), 480)
        self.assertEqual(first_finite("acc5"), 10)
        self.assertEqual(first_finite("bias240"), 0)

    def test_bias_min_periods_one(self):
        prices = load(rows_csv([("A", "2023-09-03", "6"), ("A", "2023-09-02", "4"),
                                ("A", "2023-09-01", "2")]))
        frame, _ = rebuild.build_close_frame(prices, "2023-09-01", ["A"], "ascending")
        m, _, _ = rebuild.sample_features(frame, ["2023-09-01", "2023-09-02", "2023-09-03"])
        for name in ("bias5", "bias240"):
            np.testing.assert_allclose(col(m, name), [1.0, 4 / 3, 1.5], rtol=1e-15)
        np.testing.assert_array_equal(col(m, "rsv240"), [NAN, 1.0, 1.0])

    def test_constant_close_rsv_stays_nan(self):
        days = [(date(2023, 1, 1) + timedelta(days=i)).isoformat() for i in range(30)]
        prices = load(csv_text([r("A", d, "7.5") for d in reversed(days)]))
        frame, _ = rebuild.build_close_frame(prices, days[0], ["A"], "ascending")
        m, _, stats = rebuild.sample_features(frame, days)
        for name in SPEC_FEATURES:
            if name.startswith("rsv"):
                self.assertTrue(np.isnan(col(m, name)).all(), name)
                self.assertEqual(stats[name]["nan"], 30)
        np.testing.assert_array_equal(col(m, "acc5")[10:], np.ones(20))
        np.testing.assert_array_equal(col(m, "bias20"), np.ones(30))

    def test_sampling_asof_row_order_and_values(self):
        prices = load(rows_csv(SAMPLE_ROWS))
        frame, _ = rebuild.build_close_frame(prices, "2023-09-01", ["Y", "X"], "ascending")
        m, keys, _ = rebuild.sample_features(frame, ["2023-08-01", "2023-09-06", "2023-09-30"])
        self.assertEqual(keys, [["2023-08-01", "Y"], ["2023-08-01", "X"],
                                ["2023-09-06", "Y"], ["2023-09-06", "X"],
                                ["2023-09-30", "Y"], ["2023-09-30", "X"]])
        self.assertTrue(np.isnan(m[:2]).all())  # before first index date
        np.testing.assert_allclose(col(m, "bias5")[2:],
                                   [1.0, 12 / 11, 6 / (16 / 3), 15 / (37 / 3)], rtol=1e-12)
        np.testing.assert_array_equal(col(m, "rsv")[2:], [NAN, 1.0, 1.0, 1.0])
        self.assertTrue(np.isnan(col(m, "acc5")).all())

    def test_nonfinite_close_follows_pandas_semantics(self):
        n = 18
        days = [(date(2023, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
        closes = [str(i + 1) for i in range(n)]
        closes[3], closes[12] = "NaN", "Infinity"
        prices = load(csv_text([r("A", days[i], closes[i]) for i in reversed(range(n))]))
        frame, diag = rebuild.build_close_frame(prices, days[0], ["A"], "ascending")
        self.assertEqual(diag["pre_construction"]["filtered_close"]["nan"], 1)
        self.assertEqual(diag["ffilled"]["cells"]["posinf"], 1)
        m, _, stats = rebuild.sample_features(frame, days)
        self.assertAlmostEqual(col(m, "bias5")[3], 3 / ((1 + 2 + 3 + 3) / 4), places=12)
        self.assertEqual(col(m, "acc5")[17], math.inf)    # inf / finite
        self.assertEqual(col(m, "acc5")[12], 0.0)         # finite / inf
        # pandas 2.2.3 rolling extrema exclude the infinite observation;
        # finite window extrema are 9 and 12, leaving (inf - 9) / (12 - 9).
        self.assertEqual(col(m, "rsv")[12], math.inf)
        self.assertGreaterEqual(stats["acc5"]["posinf"], 1)

    def test_nonmonotonic_index_fails_without_sorting(self):
        frame = pd.DataFrame({"X": [1.0, 2.0, 3.0]},
                             index=pd.DatetimeIndex(["2023-09-02", "2023-09-01", "2023-09-03"]))
        with self.assertRaises(rebuild.CliError) as cm:
            rebuild.sample_features(frame, ["2023-09-03"])
        self.assertEqual((cm.exception.code, cm.exception.exit_code), ("reindex_failed", 1))


class CsvTests(unittest.TestCase):
    def test_valid_special_values_string_ids_and_crlf(self):
        lines = ["0050,2023-09-02,1,NaN,1,1,-Infinity,\\N,NaN,Infinity", r("0050", "2023-09-01"),
                 r("10", "2023-09-01"), r("9", "2023-09-01")]  # "10" < "9" as strings
        for text in (csv_text(lines), csv_text(lines).replace("\n", "\r\n")):
            prices = load(text)
            self.assertEqual(prices.stock_ids, ("0050", "10", "9"))
            v = prices.stats["numeric_values"]
            self.assertEqual((v["close"]["nan"], v["volume"]["neginf"], v["pe"]["nan"],
                              v["pn"]["nan"], v["dy"]["posinf"]), (1, 1, 1, 1, 1))
            self.assertEqual(prices.stats["rows"], 4)

    def test_invalid_csv_rejected(self):
        ok_a, ok_b = r("A", "2023-09-02"), r("A", "2023-09-01")
        cases = {
            "missing_header_col": HEADER.replace(",dy", "") + "\n" + "A,2023-09-01,1,1,1,1,1,1,1\n",
            "open_null": csv_text([r("A", "2023-09-01", open_="\\N")]),
            "open_nan": csv_text([r("A", "2023-09-01", open_="NaN")]),
            "duplicate_key": csv_text([ok_b, ok_b]),
            "ascending_dates": csv_text([ok_b, ok_a]),
            "noncontiguous": csv_text([ok_a, r("B", "2023-09-01"), ok_b]),
            "blocks_descending": csv_text([r("B", "2023-09-01"), ok_b]),
            "numeric_not_string_order": csv_text([r("9", "2023-09-01"), r("10", "2023-09-01")]),
            "date_short": csv_text([r("A", "2023-9-01")]),
            "date_invalid": csv_text([r("A", "2023-02-30")]),
            "date_slash": csv_text([r("A", "2023/09/01")]),
            "date_time": csv_text([r("A", "2023-09-01T00:00:00")]),
            "empty_numeric": csv_text(["A,2023-09-01,1,1,1,1,1,,1,1"]),
            "empty_stock": csv_text([",2023-09-01,1,1,1,1,1,1,1,1"]),
            "junk_numeric": csv_text([r("A", "2023-09-01", pe="abc")]),
            "underscore_numeric": csv_text([r("A", "2023-09-01", pe="1_0")]),
            "short_row": csv_text(["A,2023-09-01,1,1,1,1,1,1,1"]),
            "extra_field": csv_text(["A,2023-09-01,1,1,1,1,1,1,1,1,1"]),
            "blank_line": csv_text([ok_a, "", ok_b]),
            "empty_quoted": csv_text(['A,2023-09-01,1,1,1,1,1,"",1,1']),
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(rebuild.CliError) as cm:
                load(text)
            self.assertEqual((cm.exception.code, cm.exception.exit_code), ("invalid_csv", 2), name)


class RequestTests(unittest.TestCase):
    def test_valid_request_keeps_order(self):
        req = rebuild.parse_request(json.dumps(request(selected_stocks=["2330", "0050"])).encode())
        self.assertEqual(req["selected_stocks"], ["2330", "0050"])

    def test_invalid_requests_rejected(self):
        base = json.dumps(request())
        cases = {
            "dup_top": base.replace("{", '{"mode": "ascending", ', 1),
            "dup_nested": base.replace('"claims": {', '"claims": {"point_in_time_verified": false, '),
            "nan": base.replace("false", "NaN", 1),
            "infinity": base.replace("false", "Infinity", 1),
            "neg_infinity": base.replace("false", "-Infinity", 1),
            "overflow_float": base.replace("false", "1e999", 1),
            "not_json": "{",
            "top_list": "[]",
        }
        bad = {
            "claim_true": {"claims": {"point_in_time_verified": True,
                                      "cache_provenance_verified": False}},
            "claim_zero": {"claims": {"point_in_time_verified": 0,
                                      "cache_provenance_verified": False}},
            "claim_missing": {"claims": {"point_in_time_verified": False}},
            "schema": {"schema": "price-feature-request/2"},
            "mode": {"mode": "descending"},
            "mode_type": {"mode": ["ascending"]},
            "start_short": {"start_date": "2023-9-01"},
            "start_invalid": {"start_date": "2023-02-29"},
            "start_time": {"start_date": "2023-09-01T00:00:00"},
            "start_out_of_bounds": {"start_date": "0001-01-01"},
            "sample_out_of_bounds": {"sample_dates": ["9999-12-31"]},
            "sample_tz": {"sample_dates": ["2023-09-30+08:00"]},
            "sample_empty": {"sample_dates": []},
            "sample_unsorted": {"sample_dates": ["2023-09-30", "2023-09-06"]},
            "sample_dup": {"sample_dates": ["2023-09-30", "2023-09-30"]},
            "start_after_last": {"start_date": "2023-10-01"},
            "stocks_empty": {"selected_stocks": []},
            "stocks_dup": {"selected_stocks": ["X", "X"]},
            "stocks_int": {"selected_stocks": [50]},
            "stocks_blank": {"selected_stocks": [""]},
        }
        raws = {k: v.encode() for k, v in cases.items()}
        raws.update({k: json.dumps(request(**v)).encode() for k, v in bad.items()})
        extra = request()
        extra["note"] = 1
        raws["extra_key"] = json.dumps(extra).encode()
        missing = request()
        del missing["claims"]
        raws["missing_key"] = json.dumps(missing).encode()
        raws["bad_utf8"] = b"\xff\xfe"
        for name, raw in raws.items():
            with self.subTest(name), self.assertRaises(rebuild.CliError) as cm:
                rebuild.parse_request(raw)
            self.assertEqual((cm.exception.code, cm.exception.exit_code),
                             ("invalid_request", 2), name)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def inputs(self, csv=None, req=None):
        prices = (csv if csv is not None else rows_csv(SAMPLE_ROWS)).encode()
        reqb = json.dumps(req if req is not None else request()).encode()
        (self.tmp / "price.csv").write_bytes(prices)
        (self.tmp / "request.json").write_bytes(reqb)
        return {"--prices": str(self.tmp / "price.csv"), "--prices-sha256": sha(prices),
                "--request": str(self.tmp / "request.json"), "--request-sha256": sha(reqb)}

    @staticmethod
    def argv(inp, out, *extra, **over):
        args = dict(inp, **{k.replace("_", "-"): v for k, v in over.items()})
        return [x for kv in args.items() for x in kv] + ["--output", str(out), *extra]

    @staticmethod
    def cli(argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = rebuild.main(argv)
        return code, out.getvalue(), err.getvalue()

    def assert_rejected(self, argv, out, error, code=2):
        rc, stdout, stderr = self.cli(argv)
        self.assertEqual(rc, code)
        self.assertEqual(stdout, "")
        payload = json.loads(stderr)
        self.assertEqual(set(payload), {"error", "detail"})
        self.assertEqual(payload["error"], error)
        self.assertFalse(os.path.lexists(out))
        return payload

    def test_success_outputs_and_determinism(self):
        inp = self.inputs()
        out1, out2 = self.tmp / "out1", self.tmp / "out2"
        rc, stdout, stderr = self.cli(self.argv(inp, out1))
        self.assertEqual((rc, stderr), (0, ""))
        summary = json.loads(stdout)
        self.assertEqual(summary["shape"], [6, 18])
        self.assertEqual(self.cli(self.argv(inp, out2))[0], 0)
        names = ["features.f64.bin", "row_keys.json", "feature_names.json", "report.json"]
        self.assertEqual(sorted(os.listdir(out1)), sorted(names))
        for name in names:
            self.assertEqual((out1 / name).read_bytes(), (out2 / name).read_bytes(), name)
        text = (out1 / "report.json").read_text()
        report = json.loads(text)
        self.assertEqual(text, json.dumps(report, sort_keys=True, indent=2) + "\n")
        self.assertNotIn(str(self.tmp), text)
        self.assertEqual(report["schema"], "price-feature-report/1")
        self.assertEqual(report["status"], "rebuilt_candidate_pit_unverified")
        self.assertEqual(report["claims"], {"point_in_time_verified": False,
                                            "cache_provenance_verified": False})
        self.assertEqual(report["inputs"], {"prices_sha256": inp["--prices-sha256"],
                                            "request_sha256": inp["--request-sha256"]})
        self.assertEqual(set(report["outputs"]), set(names) - {"report.json"})
        for name, digest in report["outputs"].items():
            self.assertEqual(digest, sha((out1 / name).read_bytes()))
        self.assertEqual(summary["outputs"]["report.json"], sha(text.encode()))
        self.assertEqual((report["snapshot"]["rows"], report["snapshot"]["stock_count"]), (6, 3))
        self.assertEqual(json.loads((out1 / "feature_names.json").read_text()), SPEC_FEATURES)
        keys = json.loads((out1 / "row_keys.json").read_text())
        self.assertEqual(keys[3], ["2023-09-06", "X"])
        raw = (out1 / "features.f64.bin").read_bytes()
        self.assertEqual(len(raw), 6 * 18 * 8)
        m = np.frombuffer(raw, dtype="<f8").reshape(6, 18)
        self.assertAlmostEqual(col(m, "bias5")[3], 12 / 11, places=12)
        self.assertTrue(np.isnan(m[0]).all())
        legacy = self.cli(self.argv(self.inputs(req=request(mode="candidate_legacy")),
                                    self.tmp / "out3"))
        self.assertEqual(legacy[0], 0, legacy[2])

    def test_hash_mismatch_each_input_checked_before_parse(self):
        inp = self.inputs(csv="garbage SECRET\n", req={"broken": True})
        for flag in ("--prices-sha256", "--request-sha256"):
            with self.subTest(flag):
                bad = dict(inp, **{flag: "0" * 64})
                other = "--request-sha256" if flag == "--prices-sha256" else "--prices-sha256"
                bad[other] = inp[other]
                self.assert_rejected(self.argv(bad, self.tmp / "out"), self.tmp / "out",
                                     "hash_mismatch")

    def test_bad_hash_format_rejected(self):
        inp = self.inputs()
        for value in ("abc", "g" * 64, "0" * 65):
            with self.subTest(value):
                self.assert_rejected(self.argv(dict(inp, **{"--prices-sha256": value}),
                                               self.tmp / "out"),
                                     self.tmp / "out", "invalid_arguments")

    def test_symlink_directory_and_missing_inputs_rejected(self):
        inp = self.inputs()
        (self.tmp / "link.csv").symlink_to(self.tmp / "price.csv")
        (self.tmp / "link.json").symlink_to(self.tmp / "request.json")
        (self.tmp / "adir").mkdir()
        variants = [("--prices", "link.csv"), ("--request", "link.json"),
                    ("--prices", "adir"), ("--request", "missing.json")]
        for flag, name in variants:
            with self.subTest(flag=flag, name=name):
                self.assert_rejected(self.argv(dict(inp, **{flag: str(self.tmp / name)}),
                                               self.tmp / "out"),
                                     self.tmp / "out", "invalid_input")

    def test_require_pit_rejected(self):
        inp = self.inputs()
        self.assert_rejected(self.argv(inp, self.tmp / "out", "--require-pit"),
                             self.tmp / "out", "pit_unverified")

    def test_existing_output_left_untouched(self):
        inp = self.inputs()
        existing = self.tmp / "existing"
        existing.mkdir()
        (existing / "keep.txt").write_text("keep")
        rc, stdout, stderr = self.cli(self.argv(inp, existing))
        self.assertEqual((rc, stdout, json.loads(stderr)["error"]), (2, "", "output_exists"))
        self.assertEqual(os.listdir(existing), ["keep.txt"])
        self.assertEqual((existing / "keep.txt").read_text(), "keep")

    def test_invalid_inputs_leave_no_output_and_do_not_echo_content(self):
        bad_csv = csv_text([r("X", "2023-09-01", pe="SECRET123")])
        payload = self.assert_rejected(self.argv(self.inputs(csv=bad_csv), self.tmp / "o1"),
                                       self.tmp / "o1", "invalid_csv")
        self.assertNotIn("SECRET123", json.dumps(payload))
        claims = {"point_in_time_verified": True, "cache_provenance_verified": False}
        self.assert_rejected(self.argv(self.inputs(req=request(claims=claims)), self.tmp / "o2"),
                             self.tmp / "o2", "invalid_request")
        self.assert_rejected(
            self.argv(self.inputs(req=request(selected_stocks=["NOPE"])), self.tmp / "o3"),
            self.tmp / "o3", "unknown_selected_stock")

    def test_write_failure_removes_only_new_output(self):
        inp = self.inputs()
        out = self.tmp / "out"
        real, calls = rebuild._write_file, []

        def flaky(path, data):
            if calls:
                raise OSError("disk full")
            calls.append(path)
            real(path, data)

        with mock.patch.object(rebuild, "_write_file", side_effect=flaky):
            self.assert_rejected(self.argv(inp, out), out, "write_failed", code=1)
        self.assertEqual(len(calls), 1)

    def test_subprocess_exit_code_and_empty_stdout(self):
        inp = self.inputs()
        out = self.tmp / "out"
        proc = subprocess.run(
            [sys.executable, str(HERE / "rebuild.py"),
             *self.argv(dict(inp, **{"--request-sha256": "f" * 64}), out)],
            capture_output=True, text=True, timeout=120)
        self.assertEqual((proc.returncode, proc.stdout), (2, ""))
        self.assertEqual(json.loads(proc.stderr)["error"], "hash_mismatch")
        self.assertFalse(out.exists())
        ok = subprocess.run([sys.executable, str(HERE / "rebuild.py"), *self.argv(inp, out)],
                            capture_output=True, text=True, timeout=120)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["shape"], [6, 18])


if __name__ == "__main__":
    unittest.main()
