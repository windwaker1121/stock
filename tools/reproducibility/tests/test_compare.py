"""Black-box tests for compare.py: run the CLI and check exit codes / output.

Pure stdlib unittest. Run from the tool directory:
    python3 -m unittest discover -s tests -v
"""
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
COMPARE = os.path.join(os.path.dirname(HERE), "compare.py")
FEATURES = ["feat_0", "feat_1"]

# Hand-written periods. P1 has a clear 2nd/3rd gap of 0.01; P2 has a tie at
# the 2nd/3rd boundary so the threshold rule selects 3 stocks.
P1 = ("2021-01-29", [("A", 0.50), ("B", 0.40), ("C", 0.39), ("D", 0.10)])
P2 = ("2021-02-26", [("A", 0.30), ("B", 0.20), ("C", 0.20), ("D", 0.05)])


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_report(periods):
    preds = []
    for date, rows in periods:
        for sid, score in rows:
            preds.append({"key": date + "|" + sid, "date": date, "stock_id": sid, "pred": score})
    return {
        "schema": "xgb-numeric-repro-probe/1",
        "status": "ok",
        "reasons": [],
        "fixture": {
            "generator_version": 1,
            "fixture_sha256": "a" * 64,
            "features_sha256": "b" * 64,
            "labels_sha256": "c" * 64,
            "keys_sha256": "d" * 64,
            "test_keys_sha256": sha("\n".join(p["key"] for p in preds)),
            "feature_names": list(FEATURES),
            "feature_names_sha256": sha(json.dumps(FEATURES, sort_keys=True, separators=(",", ":"))),
            "features_dtype": "<f4",
            "features_shape": [len(preds), len(FEATURES)],
            "labels_dtype": "<f4",
            "labels_shape": [len(preds)],
        },
        "train": {"params": {"eta": 0.25, "max_depth": 3, "seed": 1}, "num_boost_round": 4},
        "predictions": preds,
    }


def rehash_keys(report):
    report["fixture"]["test_keys_sha256"] = sha("\n".join(p["key"] for p in report["predictions"]))


def set_pred(report, date, sid, value):
    for p in report["predictions"]:
        if p["date"] == date and p["stock_id"] == sid:
            p["pred"] = value
            return
    raise KeyError((date, sid))


class CompareCLITest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.n = 0

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, obj=None, raw=None):
        self.n += 1
        path = os.path.join(self.tmp, "r%d.json" % self.n)
        with open(path, "w", encoding="utf-8") as f:
            f.write(raw if raw is not None else json.dumps(obj))
        return path

    def run_cli(self, base, cand, atol="0", rtol="0", extra=None):
        self.n += 1
        out = os.path.join(self.tmp, "out%d.json" % self.n)
        args = [sys.executable, COMPARE, "--baseline", base, "--candidate", cand, "--output", out]
        if atol is not None:
            args += ["--atol", atol]
        if rtol is not None:
            args += ["--rtol", rtol]
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)
        result = None
        if os.path.exists(out):
            with open(out, encoding="utf-8") as f:
                result = json.load(f)
        return proc.returncode, result

    def compare(self, base_obj, cand_obj, atol="0", rtol="0"):
        return self.run_cli(self.write(base_obj), self.write(cand_obj), atol, rtol)

    def period(self, result, date):
        return [p for p in result["decisions"]["periods"] if p["date"] == date][0]

    # ---- pass / numeric

    def test_identical_reports_pass_with_zero_tolerance(self):
        rep = make_report([P1, P2])
        code, res = self.compare(rep, copy.deepcopy(rep))
        self.assertEqual(code, 0)
        self.assertEqual(res["status"], "pass")
        self.assertEqual(res["numeric"]["max_abs_error"], 0.0)
        self.assertEqual(res["numeric"]["exceed_count"], 0)

    def test_tiny_difference_fails_at_zero_tolerance_and_passes_with_manual_tolerance(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        set_pred(cand, P1[0], "A", 0.5000001)
        code, res = self.compare(base, cand, "0", "0")
        self.assertEqual(code, 1)
        self.assertEqual(res["numeric"]["exceed_count"], 1)
        self.assertEqual(res["decisions"]["top2_changed_periods"], 0)
        self.assertEqual(self.compare(base, cand, "1e-6", "0")[0], 0)
        self.assertEqual(self.compare(base, cand, "0", "1e-6")[0], 0)

    # ---- decisions

    def test_boundary_swap_is_caught_even_with_wide_atol(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        set_pred(cand, P1[0], "C", 0.41)  # C overtakes B: |diff| = 0.02
        code, res = self.compare(base, cand, "1.0", "0")
        self.assertEqual(code, 1)
        self.assertEqual(res["numeric"]["exceed_count"], 0)
        p = self.period(res, P1[0])
        self.assertTrue(p["top2_set_changed"])
        self.assertEqual(p["top2_added"], ["C"])
        self.assertEqual(p["top2_removed"], ["B"])
        self.assertTrue(p["threshold_selection_changed"])
        self.assertTrue(p["boundary_risk"])  # gap 0.01 <= 2 * atol

    def test_tie_selects_more_than_two_with_threshold_and_breaks_top2_by_stock_id(self):
        rep = make_report([P1, P2])
        code, res = self.compare(rep, copy.deepcopy(rep))
        self.assertEqual(code, 0)
        p = self.period(res, P2[0])
        self.assertEqual(p["baseline"]["top2"], ["A", "B"])
        self.assertEqual(p["baseline"]["threshold_selected"], ["A", "B", "C"])
        self.assertEqual(p["threshold_count_baseline"], 3)
        self.assertTrue(p["baseline"]["tie_at_boundary"])
        self.assertTrue(p["boundary_risk"])  # tie is a risk even at zero tolerance

    def test_breaking_a_tie_changes_both_decisions(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        set_pred(cand, P2[0], "C", 0.2000001)
        code, res = self.compare(base, cand, "0.01", "0")
        self.assertEqual(code, 1)
        self.assertEqual(res["numeric"]["exceed_count"], 0)
        p = self.period(res, P2[0])
        self.assertEqual(p["candidate"]["top2"], ["A", "C"])
        self.assertEqual(p["candidate"]["threshold_selected"], ["A", "C"])
        self.assertTrue(p["top2_set_changed"])
        self.assertEqual(p["threshold_removed"], ["B"])

    # ---- fail closed (exit 2)

    def assertInvalid(self, base, cand, atol="1.0", rtol="1.0"):
        code, res = self.compare(base, cand, atol, rtol)
        self.assertEqual(code, 2)
        self.assertEqual(res["status"], "invalid")
        self.assertNotIn("numeric", res)
        self.assertTrue(res["reasons"])
        return res

    def test_fixture_hash_mismatch_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["fixture"]["features_sha256"] = "e" * 64
        res = self.assertInvalid(base, cand)
        self.assertIn("fixture.features_sha256", res["reasons"][0])

    def test_feature_order_mismatch_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["fixture"]["feature_names"] = list(reversed(FEATURES))
        self.assertInvalid(base, cand)

    def test_train_params_mismatch_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["train"]["params"]["eta"] = 0.3
        self.assertInvalid(base, cand)

    def test_missing_field_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        del cand["train"]["num_boost_round"]
        self.assertInvalid(base, cand)

    def test_missing_sample_key_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["predictions"].pop()
        rehash_keys(cand)
        self.assertInvalid(base, cand)

    def test_duplicate_key_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["predictions"].insert(1, dict(cand["predictions"][0]))
        rehash_keys(cand)
        self.assertInvalid(base, cand)

    def test_nan_literal_rejected(self):
        base = make_report([P1, P2])
        raw = json.dumps(base).replace('"pred": 0.39', '"pred": NaN', 1)
        self.assertIn("NaN", raw)
        code, res = self.run_cli(self.write(base), self.write(raw=raw), "1", "1")
        self.assertEqual(code, 2)
        self.assertEqual(res["status"], "invalid")

    def test_overflow_number_and_string_pred_rejected(self):
        base = make_report([P1, P2])
        raw = json.dumps(base).replace('"pred": 0.39', '"pred": 1e999', 1)
        self.assertEqual(self.run_cli(self.write(base), self.write(raw=raw), "1", "1")[0], 2)
        cand = copy.deepcopy(base)
        set_pred(cand, P1[0], "C", "nan")
        self.assertInvalid(base, cand)

    def test_reordered_rows_rejected_even_if_hash_updated(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["predictions"][0], cand["predictions"][1] = cand["predictions"][1], cand["predictions"][0]
        self.assertInvalid(base, cand)  # stale test_keys_sha256
        rehash_keys(cand)
        res = self.assertInvalid(base, cand)
        self.assertIn("order", res["reasons"][0])

    def test_failed_probe_status_rejected(self):
        base = make_report([P1, P2])
        cand = copy.deepcopy(base)
        cand["status"] = "fail"
        self.assertInvalid(base, cand)

    def test_tolerance_must_be_explicit_and_valid(self):
        b = self.write(make_report([P1, P2]))
        c = self.write(make_report([P1, P2]))
        self.assertEqual(self.run_cli(b, c, atol=None, rtol="0")[0], 2)
        self.assertEqual(self.run_cli(b, c, atol="0", rtol=None)[0], 2)
        self.assertEqual(self.run_cli(b, c, atol="-1", rtol="0")[0], 2)
        self.assertEqual(self.run_cli(b, c, atol="nan", rtol="0")[0], 2)


if __name__ == "__main__":
    unittest.main()
