"""Unit tests for validator.py (stdlib unittest, offline, synthetic data only)."""
import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import validator as v  # noqa: E402

DROP = object()
BASE = {
    "issuer_id": "FAKE-A",
    "metric": "monthly_revenue",
    "accounting_basis": "consolidated",
    "unit": "thousand",
    "currency": "TWD",
    "period_month": "2024-01",
    "value": 100,
    "revision_id": "FAKE-A-r1",
    "revision_seq": 1,
    "source": "synthetic",
    "published_at": "2024-02-10T09:00:00+08:00",  # 01:00Z
    "publication_verified": True,
    "first_seen_at": "2024-02-10T10:00:00+08:00",  # 02:00Z
    "first_seen_verified": True,
}
LATE = "2030-01-01T00:00:00Z"


def rec(**kw):
    r = copy.deepcopy(BASE)
    for k, val in kw.items():
        if val is DROP:
            r.pop(k, None)
        else:
            r[k] = val
    return r


def rev2(**kw):
    """Second revision of BASE key, published one day later."""
    base = dict(revision_id="FAKE-A-r2", revision_seq=2, value=200,
                published_at="2024-02-11T09:00:00+08:00", first_seen_at="2024-02-11T10:00:00+08:00")
    base.update(kw)
    return rec(**base)


def ids(snap, field="selected"):
    return [r["revision_id"] for r in snap[field]]


class NormalizeMonthTests(unittest.TestCase):
    def test_december_january_year_boundary(self):
        n = v.normalize_month(rec(period_month=DROP, legacy_label_date="2024-01-10",
                                  label_convention="period_plus1_10"))
        self.assertEqual(n["period_month"], "2023-12")
        n = v.normalize_month(rec(period_month=DROP, legacy_label_date="2023-12-10",
                                  label_convention="period_10"))
        self.assertEqual(n["period_month"], "2023-12")

    def test_leap_year_label(self):
        n = v.normalize_month(rec(period_month=DROP, legacy_label_date="2024-03-10",
                                  label_convention="period_plus1_10"))
        self.assertEqual(n["period_month"], "2024-02")
        with self.assertRaises(ValueError):  # not a real date
            v.normalize_month(rec(legacy_label_date="2023-02-29", label_convention="unknown"))
        with self.assertRaises(ValueError):  # real leap day but not day 10
            v.normalize_month(rec(period_month=DROP, legacy_label_date="2024-02-29",
                                  label_convention="period_10"))

    def test_idempotent_and_input_untouched(self):
        original = rec(legacy_label_date="2024-02-10", label_convention="period_plus1_10",
                       source_period_month="2024-01")
        pristine = copy.deepcopy(original)
        once = v.normalize_month(original)
        self.assertEqual(v.normalize_month(once), once)
        self.assertEqual(original, pristine)
        self.assertIsNot(once, original)
        self.assertEqual(once["legacy_label_date"], "2024-02-10")
        self.assertEqual(once["source_period_month"], "2024-01")
        plain = v.normalize_month(rec())
        self.assertIsNone(plain["legacy_label_date"])
        self.assertEqual(plain["label_convention"], "unknown")
        self.assertEqual(v.normalize_month(plain), plain)

    def test_unknown_convention_never_inferred(self):
        with self.assertRaises(ValueError):
            v.normalize_month(rec(period_month=DROP, legacy_label_date="2024-02-10",
                                  label_convention="unknown"))
        with self.assertRaises(ValueError):  # missing convention means unknown
            v.normalize_month(rec(period_month=DROP, legacy_label_date="2024-02-10"))
        n = v.normalize_month(rec(period_month="2024-05", legacy_label_date="2024-02-17",
                                  label_convention="unknown"))
        self.assertEqual(n["period_month"], "2024-05")
        with self.assertRaises(ValueError):
            v.normalize_month(rec(label_convention="guess"))

    def test_invalid_months_and_day10(self):
        for bad in ("2024-13", "2024-00", "0000-01", "24-01", "2024-1", 202401, "2024-01-01", " 2024-01"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                v.normalize_month(rec(period_month=bad))
        with self.assertRaises(ValueError):  # no label, no explicit month
            v.normalize_month(rec(period_month=DROP))
        with self.assertRaises(ValueError):
            v.normalize_month(rec(period_month=DROP, legacy_label_date="2024-02-11",
                                  label_convention="period_plus1_10"))
        with self.assertRaises(ValueError):  # would underflow to year 0
            v.normalize_month(rec(period_month=DROP, legacy_label_date="0001-01-10",
                                  label_convention="period_plus1_10"))

    def test_explicit_month_disagreement(self):
        with self.assertRaises(ValueError):
            v.normalize_month(rec(period_month="2024-02", legacy_label_date="2024-02-10",
                                  label_convention="period_plus1_10"))

    def test_requested_previous_year_mismatch(self):
        r = rec(period_month=DROP, legacy_label_date="2024-01-10", label_convention="period_plus1_10")
        with self.assertRaises(ValueError):
            v.normalize_month(dict(r, requested_period_month="2024-12"))
        self.assertEqual(v.normalize_month(dict(r, requested_period_month="2023-12"))["period_month"],
                         "2023-12")


class AvailabilityTests(unittest.TestCase):
    def test_market_exact_with_delay(self):
        out = v.derive_availability(rec(), "market", 60)
        self.assertEqual(out["available_at"], "2024-02-10T01:01:00Z")
        self.assertIsNone(out["quarantine_reason"])
        self.assertIn("verified_publication_exact", out["availability_basis"])
        self.assertEqual(out["published_at"], "2024-02-10T09:00:00+08:00")
        self.assertFalse(out["revision_history_complete"])
        self.assertFalse(out["evidence_independently_verified"])

    def test_day_only_next_local_midnight(self):
        r = rec(published_at=DROP, published_date="2024-02-10", publication_timezone="Asia/Taipei")
        out = v.derive_availability(r, "market")
        self.assertEqual(out["available_at"], "2024-02-10T16:00:00Z")
        self.assertEqual(out["publication_precision"], "day")
        self.assertIn("day_bound", out["availability_basis"])
        self.assertNotIn("published_at", out)
        for decision, expected in (("2024-02-10T23:59:59+08:00", []),
                                   ("2024-02-11T00:00:00+08:00", []),
                                   ("2024-02-11T00:00:01+08:00", ["FAKE-A-r1"])):
            with self.subTest(decision=decision):
                snap = v.snapshot([r], decision, "market")
                self.assertEqual(ids(snap), expected)
        self.assertEqual(snap["selected"][0]["publication_precision"], "day")

    def test_unknown_publication_market_vs_system(self):
        r = rec(published_at=DROP)
        m = v.derive_availability(r, "market")
        self.assertIsNone(m["available_at"])
        self.assertEqual(m["quarantine_reason"], "publication_unknown")
        s = v.derive_availability(r, "system")
        self.assertEqual(s["available_at"], "2024-02-10T02:00:00Z")
        self.assertIn("publication_not_used:unknown", s["availability_basis"])
        self.assertEqual(v.derive_availability(rec(publication_verified=False), "market")["quarantine_reason"],
                         "publication_unverified")
        us = v.derive_availability(rec(publication_verified=DROP), "system")
        self.assertEqual(us["available_at"], "2024-02-10T02:00:00Z")
        self.assertIn("publication_not_used:unverified", us["availability_basis"])

    def test_system_requires_verified_first_seen(self):
        self.assertEqual(v.derive_availability(rec(first_seen_verified=DROP), "system")["quarantine_reason"],
                         "first_seen_unverified")
        self.assertEqual(v.derive_availability(rec(first_seen_at=DROP), "system")["quarantine_reason"],
                         "first_seen_unknown")
        self.assertEqual(v.derive_availability(rec(first_seen_verified=DROP), "market")["available_at"],
                         "2024-02-10T01:00:00Z")

    def test_system_max_with_processed_and_delay(self):
        out = v.derive_availability(rec(processed_at="2024-02-10T11:30:00+08:00"), "system", 5)
        self.assertEqual(out["available_at"], "2024-02-10T03:30:05Z")
        self.assertIn("processed_at", out["availability_basis"])

    def test_todays_backfill_excluded_yesterday(self):
        r = rec(published_at="2024-01-09T09:00:00+08:00", first_seen_at="2024-03-05T09:00:00+08:00",
                backfill=True)
        self.assertEqual(v.derive_availability(r, "system")["available_at"], "2024-03-05T01:00:00Z")
        before = v.snapshot([r], "2024-03-04T23:59:59+08:00", "system")
        self.assertEqual((before["selected"], before["quarantined"]), ([], []))
        self.assertEqual(ids(v.snapshot([r], "2024-03-05T09:00:01+08:00", "system")), ["FAKE-A-r1"])

    def test_missing_source_and_revision_quarantined(self):
        cases = {
            "missing_source": rec(source=None, revision_id="Q-1"),
            "missing_revision_id": rec(revision_id="", revision_seq=2, published_at="2024-02-10T09:30:00+08:00"),
            "missing_revision_seq": rec(revision_id="Q-3", revision_seq=DROP),
        }
        for reason, r in cases.items():
            with self.subTest(reason=reason):
                out = v.derive_availability(r, "market")
                self.assertIn(reason, out["quarantine_reason"])
                self.assertIsNone(out["available_at"])
        for decision in ("2000-01-01T00:00:00Z", LATE):
            snap = v.snapshot(list(cases.values()), decision, "market")
            self.assertEqual(snap["selected"], [])
            self.assertEqual(len(snap["quarantined"]), 3)

    def test_naive_timestamps_rejected(self):
        for field in ("published_at", "first_seen_at", "processed_at"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                v.derive_availability(rec(**{field: "2024-02-10T09:00:00"}), "system")
        with self.assertRaises(ValueError):
            v.snapshot([rec()], "2024-02-11T00:00:00", "market")

    def test_contradictory_evidence_rejected(self):
        with self.assertRaises(ValueError):
            v.derive_availability(rec(processed_at="2024-02-10T09:59:00+08:00"), "system")
        with self.assertRaises(ValueError):  # exact publication after first observation
            v.derive_availability(rec(first_seen_at="2024-02-10T08:00:00+08:00"), "market")
        ok = v.derive_availability(rec(published_at=DROP, published_date="2024-02-10",
                                       publication_timezone="Asia/Taipei"), "system")
        self.assertEqual(ok["available_at"], "2024-02-10T16:00:00Z")  # day bound > seen is fine

    def test_type_and_schema_rejections(self):
        bad = [
            rec(value=float("nan")), rec(value=float("inf")), rec(value=True), rec(value="100"),
            rec(value=DROP), rec(revision_seq=True), rec(revision_seq=0), rec(revision_seq=1.0),
            rec(revision_id=7), rec(publication_verified="true"), rec(first_seen_verified=1),
            rec(backfill="no"), rec(revision_history_complete="yes"), rec(issuer_id=""),
            rec(currency=DROP), rec(available_at="2024-01-01T00:00:00Z"),
            rec(published_date="2024-02-10", publication_timezone="Asia/Taipei"),
            rec(published_at=DROP, published_date="2024-02-10"),
            rec(published_at=DROP, published_date="2024-02-10", publication_timezone="Mars/Base"),
        ]
        for i, r in enumerate(bad):
            with self.subTest(case=i), self.assertRaises(ValueError):
                v.derive_availability(r, "system")

    def test_delay_and_mode_rejections(self):
        for d in (-1, -0.5, True, float("nan"), float("inf"), "5", None):
            with self.subTest(delay=d), self.assertRaises(ValueError):
                v.derive_availability(rec(), "market", d)
        for m in ("legacy", "approx", "MARKET", None):
            with self.subTest(mode=m), self.assertRaises(ValueError):
                v.derive_availability(rec(), m)
        with self.assertRaises(ValueError):
            v.run({"records": [], "decisions": ["2024-01-01T00:00:00Z"], "mode": "legacy"})

    def test_revision_history_complete_carried(self):
        self.assertTrue(v.snapshot([rec(revision_history_complete=True)], LATE, "market")
                        ["selected"][0]["revision_history_complete"])
        self.assertFalse(v.snapshot([rec()], LATE, "market")["selected"][0]["revision_history_complete"])


class SnapshotTests(unittest.TestCase):
    def test_strict_before_equal_after(self):
        for decision, expected in (("2024-02-10T00:59:59Z", []), ("2024-02-10T01:00:00Z", []),
                                   ("2024-02-10T01:00:01Z", ["FAKE-A-r1"])):
            with self.subTest(decision=decision):
                self.assertEqual(ids(v.snapshot([rec()], decision, "market")), expected)

    def test_timezone_equivalent_decisions(self):
        records = [rec(), rev2(published_at="2024-02-10T01:00:01+00:00", first_seen_at="2024-02-10T02:00:00Z")]
        outs = [v.snapshot(records, d, "market") for d in
                ("2024-02-10T09:00:01+08:00", "2024-02-10T01:00:01Z", "2024-02-09T20:00:01-05:00")]
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[1], outs[2])
        self.assertEqual(outs[0]["decision_at"], "2024-02-10T01:00:01Z")
        self.assertEqual(ids(outs[0]), ["FAKE-A-r1"])

    def test_old_revision_observed_later_does_not_override(self):
        old = rec(first_seen_at="2024-02-20T09:00:00+08:00")
        new = rev2(published_at="2024-02-15T09:00:00+08:00", first_seen_at="2024-02-15T10:00:00+08:00")
        records = [new, old]
        self.assertEqual(ids(v.snapshot(records, "2024-02-14T00:00:00Z", "system")), [])
        self.assertEqual(ids(v.snapshot(records, "2024-02-16T00:00:00Z", "system")), ["FAKE-A-r2"])
        late = v.snapshot(records, "2024-02-25T00:00:00Z", "system")
        self.assertEqual(ids(late), ["FAKE-A-r2"])
        self.assertEqual(late["selected"][0]["value"], 200)
        self.assertEqual(ids(v.snapshot(records, "2024-02-12T00:00:00Z", "market")), ["FAKE-A-r1"])

    def test_duplicate_and_conflicting_identity_rejected(self):
        r = rec()
        for records in ([r, copy.deepcopy(r)],
                        [r, rec(revision_id="FAKE-A-r2")],
                        [r, rec(revision_seq=2, published_at="2024-02-10T09:30:00+08:00")]):
            with self.subTest(records=records), self.assertRaises(ValueError):
                v.snapshot(records, LATE, "market")
        self.assertEqual(len(v.snapshot([r, rec(currency="USD")], LATE, "market")["selected"]), 2)

    def test_chronology_conflicts(self):
        later_old = rec(published_at="2024-02-12T09:00:00+08:00", first_seen_at="2024-02-12T10:00:00+08:00")
        early_new = rev2()
        with self.assertRaises(ValueError):  # decreasing chronology
            v.snapshot([later_old, early_new], LATE, "market")
        with self.assertRaises(ValueError):  # identical exact instant, different offset
            v.snapshot([rec(), rev2(published_at="2024-02-10T01:00:00Z", first_seen_at="2024-02-10T02:00:00Z")],
                       LATE, "market")
        day = dict(published_at=DROP, published_date="2024-02-10", publication_timezone="Asia/Taipei")
        snap = v.snapshot([rec(**day), rev2(**day, first_seen_at=DROP)], "2024-02-12T00:00:00Z", "market")
        self.assertEqual(ids(snap), ["FAKE-A-r2"])
        self.assertEqual(snap["selected"][0]["publication_precision"], "day")
        unverified = rev2(publication_verified=False)  # does not create chronology
        snap = v.snapshot([later_old, unverified], "2024-02-13T00:00:00Z", "market")
        self.assertEqual(ids(snap), ["FAKE-A-r1"])
        self.assertEqual(ids(snap, "quarantined"), ["FAKE-A-r2"])

    def test_input_order_invariant(self):
        records = [
            rec(), rev2(),
            rec(issuer_id="FAKE-B", revision_id="FAKE-B-r1"),
            rec(issuer_id="FAKE-B", revision_id="FAKE-B-r9", revision_seq=2, source=None,
                published_at="2024-02-11T09:00:00+08:00", first_seen_at="2024-02-11T10:00:00+08:00"),
            rec(issuer_id="FAKE-B", revision_id="FAKE-B-rx", revision_seq=DROP, value=7),
        ]
        for mode in v.MODES:
            for d in ("2024-02-10T12:00:00Z", LATE):
                base = v.snapshot(records, d, mode)
                self.assertEqual(v.snapshot(list(reversed(records)), d, mode), base)
                self.assertEqual(v.snapshot([records[i] for i in (2, 0, 4, 3, 1)], d, mode), base)

    def test_business_key_separation(self):
        records = [rec(value=1), rec(currency="USD", value=2), rec(accounting_basis="standalone", value=3),
                   rec(period_month="2023-12", value=4),
                   rec(issuer_id="FAKE-B", value=5, published_at="2024-03-01T09:00:00+08:00",
                       first_seen_at="2024-03-01T10:00:00+08:00")]
        sel = v.snapshot(records, "2024-02-20T00:00:00Z", "market")["selected"]
        self.assertEqual(sorted(r["value"] for r in sel), [1, 2, 3, 4])
        self.assertTrue(all(r["issuer_id"] == "FAKE-A" for r in sel))

    def test_decisions_strictly_ordered(self):
        base = {"records": [rec()], "mode": "market"}
        for decisions in (["2024-03-01T00:00:00Z", "2024-02-01T00:00:00Z"],
                          ["2024-02-01T00:00:00Z", "2024-02-01T00:00:00Z"],
                          ["2024-02-01T08:00:00+08:00", "2024-02-01T00:00:00Z"],
                          [], "2024-02-01T00:00:00Z"):
            with self.subTest(decisions=decisions), self.assertRaises(ValueError):
                v.run(dict(base, decisions=decisions))
        ok = v.run(dict(base, decisions=["2024-02-01T00:00:00Z", "2024-02-01T00:00:01Z"]))
        self.assertEqual(len(ok["snapshots"]), 2)
        with self.assertRaises(ValueError):  # typo'd top-level field
            v.run(dict(base, decisions=["2024-02-01T00:00:00Z"], delay=5))

    def test_identical_cutoff_across_schedules(self):
        records = [rec(), rev2(published_at="2024-02-20T09:00:00+08:00", first_seen_at="2024-02-20T10:00:00+08:00"),
                   rec(issuer_id="FAKE-B", revision_id="FAKE-B-r1", published_at="2024-03-02T09:00:00+08:00",
                       first_seen_at="2024-03-02T10:00:00+08:00")]
        cutoff = "2024-03-01T00:00:00Z"
        schedules = (["2024-02-01T00:00:00Z", cutoff, "2024-04-01T00:00:00Z"],
                     ["2024-02-02T00:00:00Z", "2024-02-16T00:00:00Z", cutoff],
                     ["2024-02-09T00:00:00Z", "2024-02-16T00:00:00Z", "2024-02-23T00:00:00Z", cutoff,
                      "2024-03-08T00:00:00Z"])
        found = []
        for sched in schedules:
            out = v.run({"records": records, "decisions": sched, "mode": "system"})
            found.append(next(s for s in out["snapshots"] if s["decision_at"] == cutoff))
        self.assertEqual(found[0], found[1])
        self.assertEqual(found[1], found[2])
        self.assertEqual(ids(found[0]), ["FAKE-A-r2"])

    def test_future_versions_cannot_alter_past(self):
        past = [rec(), rec(issuer_id="FAKE-B", revision_id="FAKE-B-r1")]
        future = [rev2(value=999, published_at="2024-06-01T09:00:00+08:00", first_seen_at="2024-06-01T10:00:00+08:00"),
                  rec(issuer_id="FAKE-B", revision_id="FAKE-B-r2", revision_seq=2, value=999,
                      published_at="2024-06-02T09:00:00+08:00", first_seen_at="2024-06-02T10:00:00+08:00"),
                  rec(issuer_id="FAKE-C", revision_id="FAKE-C-r1", published_at="2024-07-01T09:00:00+08:00",
                      first_seen_at="2024-07-01T10:00:00+08:00")]
        for mode in v.MODES:
            d = "2024-03-01T00:00:00Z"
            self.assertEqual(v.snapshot(past, d, mode), v.snapshot(past + future, d, mode))


class FixtureCliTests(unittest.TestCase):
    FIXTURE = HERE / "fixture.json"

    def test_fixture_snapshots(self):
        out = v.run(json.loads(self.FIXTURE.read_text(encoding="utf-8")))
        self.assertTrue(out["signal_only"])
        self.assertEqual([ids(s) for s in out["snapshots"]], [
            ["FAKE-A-2024-01-r1", "FAKE-B-2024-01-r1"],
            ["FAKE-A-2024-01-r2", "FAKE-B-2024-01-r1"],
            ["FAKE-A-2024-01-r2", "FAKE-B-2023-12-r1", "FAKE-B-2024-01-r1"],
        ])
        for s in out["snapshots"]:
            self.assertEqual(ids(s, "quarantined"), ["FAKE-B-2024-02-r1"])
            self.assertEqual(s["quarantined"][0]["quarantine_reason"], "missing_source")

    def test_cli_success_and_structured_errors(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = v.main([str(self.FIXTURE)])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(buf.getvalue())["snapshots"]), 3)
        with tempfile.TemporaryDirectory() as tmp:
            bad_mode = Path(tmp) / "bad_mode.json"
            bad_mode.write_text(json.dumps({"records": [], "decisions": [LATE], "mode": "legacy"}))
            nan = Path(tmp) / "nan.json"
            nan.write_text('{"records": [{"value": NaN}], "decisions": ["%s"], "mode": "market"}' % LATE)
            for path in (bad_mode, nan, Path(tmp) / "missing.json"):
                err, out = io.StringIO(), io.StringIO()
                with self.subTest(path=path.name), redirect_stderr(err), redirect_stdout(out):
                    code = v.main([str(path)])
                self.assertNotEqual(code, 0)
                self.assertIn("error", json.loads(err.getvalue()))
                self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
