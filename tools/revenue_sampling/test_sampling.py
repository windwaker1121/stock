"""Hand-built synthetic publication events for sampling.sample_momentum (stdlib unittest)."""
from __future__ import annotations

import copy
import json
import math
import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import sampling
import validator
from sampling import InputError, sample_momentum

S = {"issuer_id": "2330", "metric": "revenue", "accounting_basis": "consolidated",
     "unit": "TWD_thousand", "currency": "TWD"}
TOP_KEYS = {"schema", "signal_only", "evidence_independently_verified", "mode", "delay_seconds",
            "anchor_policy", "lags", "series", "rows", "offline_quality"}
ROW_KEYS = {"decision_at", "series", "anchor_period_month", "features"}
FEATURE_KEYS = {"lag", "numerator_month", "denominator_month", "status", "value",
                "value_float64_hex", "numerator", "denominator", "feature_available_at"}
OPERAND_KEYS = {"period_month", "revision_id", "revision_seq", "value_float64",
                "value_float64_hex", "available_at", "availability_basis",
                "revision_history_complete"}


def ser(**over):
    d = dict(S)
    d.update(over)
    return d


def rec(period, value, published_at=None, seq=1, rid=None, **extra):
    r = dict(S)
    for f in list(extra):
        if f in S:
            r[f] = extra.pop(f)
    if rid is None:
        rid = f"{r['issuer_id']}|{r['accounting_basis']}|{r['currency']}|{period}|r{seq}"
    r.update({"period_month": period, "value": value, "source": "synthetic-fixture",
              "revision_id": rid, "revision_seq": seq})
    if published_at is not None:
        r["published_at"] = published_at
        r["publication_verified"] = True
    r.update(extra)
    return r


def payload(records, decisions, mode="market", delay=0):
    return {"records": records, "decisions": decisions, "mode": mode,
            "delay_seconds": delay, "description": "synthetic event fixture"}


BASE = [
    rec("2024-01", 100, "2024-02-10T08:00:00Z"),
    rec("2024-02", 120, "2024-03-10T08:00:00Z"),
    rec("2024-03", 90, "2024-04-10T08:00:00Z"),
]
JAN_REVISION = rec("2024-01", 120, "2024-05-01T08:00:00Z", seq=2)


def row(out, decision_at, s=S):
    for r in out["rows"]:
        if r["decision_at"] == decision_at and r["series"] == s:
            return r
    raise AssertionError(f"no row for {decision_at} {s}")


def feat(r, lag):
    for f in r["features"]:
        if f["lag"] == lag:
            return f
    raise AssertionError(f"no lag {lag}")


def weekly(start, count, step_days=7):
    t0 = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    return [(t0 + timedelta(days=step_days * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            for i in range(count)]


def dumps(out):
    return json.dumps(out, allow_nan=False, sort_keys=True)


class PlanningExamples(unittest.TestCase):
    def test_jan_feb_mar_lags_and_shape(self):
        out = sample_momentum(payload(BASE, ["2024-04-15T00:00:00Z"]), [S], [1, 0])
        self.assertEqual(set(out), TOP_KEYS)
        self.assertEqual(out["schema"], "revenue-momentum-events/1")
        self.assertIs(out["signal_only"], True)
        self.assertIs(out["evidence_independently_verified"], False)
        self.assertEqual(out["anchor_policy"], "latest_available_period")
        self.assertEqual(out["mode"], "market")
        self.assertEqual(out["delay_seconds"], 0)
        self.assertEqual(out["lags"], [0, 1])
        self.assertEqual(out["series"], [S])
        self.assertEqual(out["offline_quality"], {
            "scope": "whole_input_not_historical_feature",
            "input_records": 3, "quarantined_records": 0})
        self.assertEqual(len(out["rows"]), 1)
        r = out["rows"][0]
        self.assertEqual(set(r), ROW_KEYS)
        self.assertEqual(r["decision_at"], "2024-04-15T00:00:00Z")
        self.assertEqual(r["anchor_period_month"], "2024-03")
        self.assertEqual([f["lag"] for f in r["features"]], [0, 1])
        f0, f1 = feat(r, 0), feat(r, 1)
        for f in (f0, f1):
            self.assertEqual(set(f), FEATURE_KEYS)
            self.assertEqual(f["status"], "ok")
            self.assertEqual(set(f["numerator"]), OPERAND_KEYS)
            self.assertEqual(set(f["denominator"]), OPERAND_KEYS)
        self.assertEqual(f0["value"], 0.75)
        self.assertEqual(f0["value_float64_hex"], (0.75).hex())
        self.assertEqual((f0["numerator_month"], f0["denominator_month"]), ("2024-03", "2024-02"))
        self.assertEqual(f0["feature_available_at"], "2024-04-10T08:00:00Z")
        self.assertEqual(f1["value"], 1.2)
        self.assertEqual((f1["numerator_month"], f1["denominator_month"]), ("2024-02", "2024-01"))
        self.assertEqual(f1["feature_available_at"], "2024-03-10T08:00:00Z")
        den = f1["denominator"]
        self.assertEqual(den["revision_id"], BASE[0]["revision_id"])
        self.assertEqual(den["revision_seq"], 1)
        self.assertEqual(den["value_float64"], 100.0)
        self.assertIs(type(den["value_float64"]), float)
        self.assertEqual(den["value_float64_hex"], (100.0).hex())
        self.assertEqual(den["available_at"], "2024-02-10T08:00:00Z")
        self.assertTrue(den["availability_basis"].startswith("market:"))
        self.assertIs(den["revision_history_complete"], False)
        dumps(out)

    def test_late_revision_changes_denominator_not_anchor_or_past(self):
        decisions = ["2024-04-20T00:00:00Z", "2024-05-02T00:00:00Z"]
        out = sample_momentum(payload(BASE + [JAN_REVISION], decisions), [S], [0, 1])
        before, after = row(out, decisions[0]), row(out, decisions[1])
        self.assertEqual(before["anchor_period_month"], "2024-03")
        self.assertEqual(after["anchor_period_month"], "2024-03")
        self.assertEqual(feat(before, 1)["value"], 1.2)
        self.assertEqual(feat(before, 1)["denominator"]["revision_seq"], 1)
        self.assertEqual(feat(after, 1)["value"], 1.0)
        self.assertEqual(feat(after, 1)["denominator"]["revision_seq"], 2)
        self.assertEqual(feat(after, 1)["feature_available_at"], "2024-05-01T08:00:00Z")
        self.assertEqual(feat(before, 0), feat(after, 0))
        alone = sample_momentum(payload(BASE + [JAN_REVISION], decisions[:1]), [S], [0, 1])
        self.assertEqual(alone["rows"], [before])


class Timing(unittest.TestCase):
    def anchors(self, records, decisions, mode="market", delay=0):
        out = sample_momentum(payload(records, decisions, mode, delay), [S], [0])
        return [r["anchor_period_month"] for r in out["rows"]], out

    def test_equal_cutoff_excluded_plus_one_microsecond_included(self):
        a, out = self.anchors(BASE, ["2024-04-10T08:00:00Z", "2024-04-10T08:00:00.000001Z"])
        self.assertEqual(a, ["2024-02", "2024-03"])
        self.assertEqual(feat(out["rows"][0], 0)["value"], 1.2)

    def test_same_instant_in_different_offsets(self):
        recs = BASE[:2] + [rec("2024-03", 90, "2024-04-10T17:00:00+09:00")]
        a, out = self.anchors(recs, ["2024-04-10T16:00:00+08:00", "2024-04-10T03:00:00.000001-05:00"])
        self.assertEqual(a, ["2024-02", "2024-03"])
        self.assertEqual([r["decision_at"] for r in out["rows"]],
                         ["2024-04-10T08:00:00Z", "2024-04-10T08:00:00.000001Z"])
        self.assertEqual(feat(out["rows"][1], 0)["numerator"]["available_at"], "2024-04-10T08:00:00Z")

    def test_day_precision_uses_next_local_midnight(self):
        mar = rec("2024-03", 90, None, published_date="2024-04-10",
                  publication_timezone="Asia/Taipei", publication_verified=True)
        a, out = self.anchors(BASE[:2] + [mar], [
            "2024-04-10T23:00:00+08:00", "2024-04-10T16:00:00Z", "2024-04-10T16:00:00.000001Z"])
        self.assertEqual(a, ["2024-02", "2024-02", "2024-03"])
        num = feat(out["rows"][2], 0)["numerator"]
        self.assertEqual(num["available_at"], "2024-04-10T16:00:00Z")
        self.assertIn("verified_publication_day_bound", num["availability_basis"])

    def test_leap_day_publication_bound(self):
        jan = rec("2024-01", 100, None, published_date="2024-02-29",
                  publication_timezone="Asia/Taipei", publication_verified=True)
        dec = rec("2023-12", 50, "2024-01-10T08:00:00Z")
        a, _ = self.anchors([dec, jan], ["2024-02-29T16:00:00Z", "2024-02-29T16:00:00.000001Z"])
        self.assertEqual(a, ["2023-12", "2024-01"])

    def test_delay_seconds(self):
        a, out = self.anchors(BASE, ["2024-04-10T08:01:00Z", "2024-04-10T08:01:00.000001Z"], delay=60)
        self.assertEqual(a, ["2024-02", "2024-03"])
        self.assertEqual(out["delay_seconds"], 60)
        self.assertEqual(feat(out["rows"][1], 0)["numerator"]["available_at"], "2024-04-10T08:01:00Z")

    def test_system_first_seen_and_backfill_do_not_leak_backwards(self):
        def sysrec(period, value, pub, seen, **kw):
            return rec(period, value, pub, first_seen_at=seen, first_seen_verified=True, **kw)
        recs = [
            sysrec("2024-01", 100, "2024-02-10T08:00:00Z", "2024-02-10T09:00:00Z"),
            sysrec("2024-02", 120, "2024-03-10T08:00:00Z", "2024-03-10T09:00:00Z"),
            sysrec("2024-03", 90, "2024-04-10T08:00:00Z", "2024-06-01T00:00:00Z", backfill=True),
        ]
        decisions = ["2024-05-01T00:00:00Z", "2024-06-01T00:00:00Z", "2024-06-01T00:00:00.000001Z"]
        sys_a, sys_out = self.anchors(recs, decisions, mode="system")
        mkt_a, _ = self.anchors(recs, decisions, mode="market")
        self.assertEqual(sys_a, ["2024-02", "2024-02", "2024-03"])
        self.assertEqual(mkt_a, ["2024-03", "2024-03", "2024-03"])
        self.assertEqual(sys_out["mode"], "system")
        self.assertEqual(feat(sys_out["rows"][2], 0)["feature_available_at"], "2024-06-01T00:00:00Z")

    def test_older_revision_seen_later_still_uses_higher_seq(self):
        def sysrec(period, value, seen, seq):
            return rec(period, value, None, seq=seq, first_seen_at=seen, first_seen_verified=True)
        recs = [
            sysrec("2024-01", 100, "2024-03-01T00:00:00Z", 1),  # old version arrives late
            sysrec("2024-01", 120, "2024-02-15T00:00:00Z", 2),
            sysrec("2024-02", 120, "2024-03-11T00:00:00Z", 1),
        ]
        out = sample_momentum(payload(recs, ["2024-02-20T00:00:00Z", "2024-03-15T00:00:00Z"], "system"),
                              [S], [0])
        early, late = out["rows"]
        self.assertEqual(early["anchor_period_month"], "2024-01")
        self.assertEqual(feat(early, 0)["status"], "denominator_missing")
        self.assertEqual(feat(early, 0)["numerator"]["revision_seq"], 2)
        self.assertEqual(feat(late, 0)["value"], 1.0)
        self.assertEqual(feat(late, 0)["denominator"]["revision_seq"], 2)


class MonthArithmetic(unittest.TestCase):
    def test_missing_month_is_not_skipped(self):
        recs = [BASE[0], BASE[2]]  # Jan, Mar; no Feb
        out = sample_momentum(payload(recs, ["2024-04-15T00:00:00Z"]), [S], [0, 1, 2])
        r = out["rows"][0]
        self.assertEqual(r["anchor_period_month"], "2024-03")
        f0, f1, f2 = feat(r, 0), feat(r, 1), feat(r, 2)
        self.assertEqual(f0["status"], "denominator_missing")
        self.assertEqual(f0["denominator_month"], "2024-02")
        self.assertIsNone(f0["denominator"])
        self.assertEqual(f0["numerator"]["period_month"], "2024-03")
        self.assertIsNone(f0["value"])
        self.assertIsNone(f0["value_float64_hex"])
        self.assertIsNone(f0["feature_available_at"])
        self.assertEqual(f1["status"], "numerator_missing")
        self.assertIsNone(f1["numerator"])
        self.assertEqual(f1["denominator"]["period_month"], "2024-01")
        self.assertEqual(f2["status"], "denominator_missing")
        self.assertEqual((f2["numerator_month"], f2["denominator_month"]), ("2024-01", "2023-12"))

    def test_cross_year(self):
        recs = [rec("2023-12", 50, "2024-01-10T08:00:00Z"), rec("2024-01", 100, "2024-02-10T08:00:00Z")]
        out = sample_momentum(payload(recs, ["2024-03-01T00:00:00Z"]), [S], [0])
        f = feat(out["rows"][0], 0)
        self.assertEqual((f["numerator_month"], f["denominator_month"]), ("2024-01", "2023-12"))
        self.assertEqual(f["value"], 2.0)

    def test_year_0001_underflow(self):
        recs = [rec("0001-01", 10, "0001-02-10T00:00:00Z"), rec("0001-02", 20, "0001-03-10T00:00:00Z")]
        out = sample_momentum(payload(recs, ["0001-04-01T00:00:00Z"]), [S], [0, 1, 2])
        r = out["rows"][0]
        self.assertEqual(r["anchor_period_month"], "0001-02")
        self.assertEqual(feat(r, 0)["value"], 2.0)
        f1 = feat(r, 1)
        self.assertEqual(f1["status"], "period_out_of_range")
        self.assertEqual(f1["numerator_month"], "0001-01")
        self.assertIsNone(f1["denominator_month"])
        self.assertEqual(f1["numerator"]["value_float64"], 10.0)
        self.assertIsNone(f1["denominator"])
        self.assertIsNone(f1["value"])
        self.assertIsNone(f1["feature_available_at"])
        f2 = feat(r, 2)
        self.assertEqual(f2["status"], "period_out_of_range")
        self.assertIsNone(f2["numerator_month"])
        self.assertIsNone(f2["denominator_month"])
        self.assertIsNone(f2["numerator"])
        dumps(out)

    def test_no_anchor(self):
        out = sample_momentum(payload(BASE, ["2024-01-01T00:00:00Z"]), [S], [0, 3])
        r = out["rows"][0]
        self.assertIsNone(r["anchor_period_month"])
        for f in r["features"]:
            self.assertEqual(f["status"], "no_available_period")
            self.assertIsNone(f["numerator_month"])
            self.assertIsNone(f["denominator_month"])
            self.assertIsNone(f["numerator"])
            self.assertIsNone(f["denominator"])
            self.assertIsNone(f["value"])

    def test_lag_bounds_accepted(self):
        out = sample_momentum(payload(BASE, ["2024-04-15T00:00:00Z"]), [S], (120, 0))
        f = feat(out["rows"][0], 120)
        self.assertEqual((f["numerator_month"], f["denominator_month"]), ("2014-03", "2014-02"))
        self.assertEqual(f["status"], "numerator_missing")


class Numerics(unittest.TestCase):
    CASES = {
        "Z0": (0, 5),
        "NZ": (-0.0, 5),
        "NEG": (-200, 50),
        "SZ": (-7, 0),
        "OVF": (1e-308, 1e308),
        "UNF": (1e308, 1e-308),
        "BIG": (10 ** 20, 3 * 10 ** 20),
    }

    def setUp(self):
        recs = []
        for issuer, (jan, feb) in self.CASES.items():
            recs.append(rec("2024-01", jan, "2024-02-10T08:00:00Z", issuer_id=issuer))
            recs.append(rec("2024-02", feb, "2024-03-10T08:00:00Z", issuer_id=issuer))
        self.out = sample_momentum(payload(recs, ["2024-04-01T00:00:00Z"]),
                                   [ser(issuer_id=i) for i in self.CASES], [0])
        self.f = {r["series"]["issuer_id"]: feat(r, 0) for r in self.out["rows"]}

    def test_zero_and_negative_zero_denominator(self):
        for issuer in ("Z0", "NZ"):
            f = self.f[issuer]
            self.assertEqual(f["status"], "zero_denominator")
            self.assertIsNone(f["value"])
            self.assertIsNone(f["feature_available_at"])
            self.assertIsNotNone(f["numerator"])
            self.assertIsNotNone(f["denominator"])
        self.assertEqual(self.f["NZ"]["denominator"]["value_float64_hex"], (-0.0).hex())

    def test_negative_values_and_signed_zero(self):
        self.assertEqual(self.f["NEG"]["value"], -0.25)
        sz = self.f["SZ"]
        self.assertEqual(sz["status"], "ok")
        self.assertEqual(sz["value"], 0.0)
        self.assertEqual(math.copysign(1.0, sz["value"]), -1.0)
        self.assertEqual(sz["value_float64_hex"], "-0x0.0p+0")

    def test_overflow_and_underflow(self):
        ovf = self.f["OVF"]
        self.assertEqual(ovf["status"], "nonfinite_ratio")
        self.assertIsNone(ovf["value"])
        self.assertIsNone(ovf["value_float64_hex"])
        self.assertIsNone(ovf["feature_available_at"])
        unf = self.f["UNF"]
        self.assertEqual(unf["status"], "ok")
        self.assertEqual(unf["value_float64_hex"], "0x0.0p+0")

    def test_big_int_converted_to_float64(self):
        big = self.f["BIG"]
        self.assertEqual(big["value"], 3.0)
        self.assertIs(type(big["numerator"]["value_float64"]), float)
        self.assertEqual(big["numerator"]["value_float64"], float(3 * 10 ** 20))

    def test_json_serializable_without_nan(self):
        text = dumps(self.out)
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)


class SeriesIsolation(unittest.TestCase):
    def test_currency_and_basis_do_not_mix(self):
        standalone = ser(accounting_basis="standalone")
        recs = list(BASE) + [
            rec("2024-02", 1, "2024-03-10T08:00:00Z", currency="USD"),
            rec("2024-03", 999, "2024-04-10T08:00:00Z", currency="USD"),
            rec("2024-02", 40, "2024-03-10T08:00:00Z", accounting_basis="standalone"),
            rec("2024-03", 10, "2024-04-10T08:00:00Z", accounting_basis="standalone"),
        ]
        out = sample_momentum(payload(recs, ["2024-04-15T00:00:00Z"]), [standalone, S], [0])
        self.assertEqual(out["series"], [S, standalone])
        self.assertEqual(len(out["rows"]), 2)
        self.assertEqual(feat(row(out, "2024-04-15T00:00:00Z", S), 0)["value"], 0.75)
        self.assertEqual(feat(row(out, "2024-04-15T00:00:00Z", standalone), 0)["value"], 0.25)

    def test_series_strings_not_trimmed(self):
        padded = ser(issuer_id="2330 ")
        out = sample_momentum(payload(BASE, ["2024-04-15T00:00:00Z"]), [padded], [0])
        self.assertEqual(out["series"], [padded])
        self.assertIsNone(out["rows"][0]["anchor_period_month"])

    def test_declared_series_without_records_and_unlisted_records(self):
        ghost = ser(issuer_id="2454")
        recs = BASE + [rec("2024-03", 5, "2024-04-10T08:00:00Z", issuer_id="9999")]
        out = sample_momentum(payload(recs, ["2024-04-15T00:00:00Z"]), [ghost, S], [0])
        self.assertEqual([r["series"]["issuer_id"] for r in out["rows"]], ["2330", "2454"])
        self.assertIsNone(row(out, "2024-04-15T00:00:00Z", ghost)["anchor_period_month"])


class Determinism(unittest.TestCase):
    def setUp(self):
        self.recs = BASE + [JAN_REVISION] + [
            rec("2024-02", 40, "2024-03-10T08:00:00Z", accounting_basis="standalone"),
            rec("2024-03", 10, "2024-04-10T08:00:00Z", accounting_basis="standalone"),
            rec("2024-04", 1, None),  # quarantined: publication unknown
        ]
        self.series = [S, ser(accounting_basis="standalone")]
        self.decisions = ["2024-03-01T00:00:00Z", "2024-04-20T00:00:00Z", "2024-05-02T00:00:00Z"]

    def test_order_independent_and_repeatable(self):
        a = sample_momentum(payload(self.recs, self.decisions), self.series, [0, 1])
        shuffled = list(self.recs)
        random.Random(7).shuffle(shuffled)
        b = sample_momentum(payload(shuffled, self.decisions), list(reversed(self.series)), (1, 0))
        c = sample_momentum(payload(self.recs, self.decisions), self.series, [0, 1])
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertEqual(a["offline_quality"]["quarantined_records"], 1)

    def test_inputs_not_modified(self):
        p = payload(self.recs, self.decisions)
        series, lags = list(self.series), [1, 0]
        snapshot = copy.deepcopy((p, series, lags))
        sample_momentum(p, series, lags)
        self.assertEqual((p, series, lags), snapshot)

    def test_no_shared_mutable_objects(self):
        series, lags = list(self.series), [0, 1]
        out = sample_momentum(payload(self.recs, self.decisions), series, lags)
        ref = copy.deepcopy(out)
        self.assertIsNot(out["lags"], lags)
        for s_in, s_out in zip(sorted(series, key=lambda d: tuple(d.values())), out["series"]):
            self.assertIsNot(s_in, s_out)
        series_ids = {id(s) for s in out["series"]} | {id(s) for s in series}
        row_series_ids = [id(r["series"]) for r in out["rows"]]
        self.assertEqual(len(set(row_series_ids)), len(row_series_ids))
        self.assertFalse(series_ids & set(row_series_ids))
        out["series"][0]["issuer_id"] = "mutated"
        out["lags"].append(99)
        out["rows"][-1]["features"][0]["numerator"]["revision_id"] = "mutated"
        again = sample_momentum(payload(self.recs, self.decisions), series, lags)
        self.assertEqual(again, ref)
        self.assertEqual(series, self.series)
        self.assertEqual(lags, [0, 1])

    def test_future_records_do_not_change_past_rows(self):
        past = self.decisions[:2]
        base = sample_momentum(payload(self.recs, past), self.series, [0, 1])
        extra = [
            rec("2024-02", 100, "2024-06-01T08:00:00Z", seq=2),          # future revision
            # future valid April: distinct revision2 (setUp already has April revision1,
            # quarantined for unknown publication); not a duplicate, not deduped
            rec("2024-04", 80, "2024-05-10T08:00:00Z", seq=2),
            rec("2024-03", 7, "2024-04-10T08:00:00Z", issuer_id="9999"),  # new issuer
            rec("2024-05", 1, "2024-06-10T08:00:00Z", seq=None),          # future quarantined
        ]
        more = sample_momentum(payload(self.recs + extra, past + ["2024-07-01T00:00:00Z"]),
                               self.series, [0, 1])
        self.assertEqual(more["series"], base["series"])
        self.assertEqual([r for r in more["rows"] if r["decision_at"] in past], base["rows"])
        self.assertNotEqual(more["offline_quality"], base["offline_quality"])
        self.assertEqual(more["offline_quality"]["quarantined_records"], 2)


class Schedules(unittest.TestCase):
    def test_month_biweek_week_agree_on_shared_instants(self):
        week = weekly("2024-01-01T00:00:00", 26)
        biweek, month = week[::2], week[::4]
        recs = BASE + [JAN_REVISION]
        outs = {name: sample_momentum(payload(recs, d), [S], [0, 1])
                for name, d in (("week", week), ("biweek", biweek), ("month", month))}
        idx = {name: {r["decision_at"]: r for r in o["rows"]} for name, o in outs.items()}
        for d in month:
            self.assertEqual(idx["month"][d], idx["week"][d])
            self.assertEqual(idx["biweek"][d], idx["week"][d])
        for d in biweek:
            self.assertEqual(idx["biweek"][d], idx["week"][d])

    def test_weekly_expand_then_shift_differs_from_month_lag(self):
        """Synthetic demonstration only: no model, no performance claim."""
        week = weekly("2024-01-01T00:00:00", 20)
        out = sample_momentum(payload(BASE, week), [S], [0, 1])
        rows = out["rows"]
        # as-of latest-month value per week (forward-filled by construction)
        v = [None if r["anchor_period_month"] is None else feat(r, 0)["numerator"]["value_float64"]
             for r in rows]
        t = week.index("2024-04-29T00:00:00Z")
        self.assertIsNotNone(v[t - 2])
        wrong_mom0 = v[t] / v[t - 1]          # (rev/rev.shift(1)) on weekly rows
        wrong_mom1 = v[t - 1] / v[t - 2]      # ...then .shift(1) in weeks
        self.assertEqual((wrong_mom0, wrong_mom1), (1.0, 1.0))
        self.assertEqual(feat(rows[t], 0)["value"], 0.75)
        self.assertEqual(feat(rows[t], 1)["value"], 1.2)
        self.assertNotEqual(wrong_mom0, feat(rows[t], 0)["value"])
        self.assertNotEqual(wrong_mom1, feat(rows[t], 1)["value"])
        for r in rows:
            if r["anchor_period_month"] == "2024-03":
                self.assertEqual(feat(r, 0)["value"], 0.75)


_UNSET = object()  # unique default sentinel; an explicit None is a real (invalid) argument


class Rejections(unittest.TestCase):
    D = ["2024-04-15T00:00:00Z"]

    def assert_rejected_before_run(self, p, series=_UNSET, lags=_UNSET):
        series = [S] if series is _UNSET else series
        lags = [0] if lags is _UNSET else lags
        with mock.patch.object(sampling._validator, "run",
                               side_effect=AssertionError("validator must not run")) as run:
            with self.assertRaises(InputError) as ctx:
                sample_momentum(p, series, lags)
            self.assertEqual(run.call_count, 0)
        self.assertIsNone(ctx.exception.__context__)
        return ctx.exception

    def test_payload_records_decisions_shape(self):
        class D(dict):
            pass
        cases = [
            [], None, D(payload(BASE, self.D)),
            {"decisions": self.D, "mode": "market"},
            payload(tuple(BASE), self.D),
            payload([{}] * 10_001, self.D),
            payload(BASE, tuple(self.D)), payload(BASE, []),
            payload(BASE, ["x"] * 501),
            payload([{}] * 1001, ["x"] * 500),
        ]
        for p in cases:
            with self.subTest(p=type(p).__name__):
                self.assert_rejected_before_run(p)

    def test_series_validation(self):
        p = payload(BASE, self.D)

        class Str(str):
            pass

        class D(dict):
            pass
        bad = [
            [], (), {}, "2330", None, S,
            [ser(issuer_id=f"i{i}") for i in range(501)],
            [S, dict(S)],
            [dict(S, extra="x")],
            [{k: v for k, v in S.items() if k != "unit"}],
            [ser(issuer_id=2330)], [ser(issuer_id="   ")], [ser(issuer_id="")],
            [ser(issuer_id="a" * 129)], [ser(currency="T\x00WD")],
            [ser(issuer_id=Str("2330"))], [D(S)],
        ]
        for s in bad:
            with self.subTest(series=repr(s)[:60]):
                self.assert_rejected_before_run(p, series=s)
        ok = sample_momentum(p, [ser(issuer_id="a" * 128)], [0])
        self.assertEqual(ok["series"][0]["issuer_id"], "a" * 128)

    def test_lags_validation(self):
        p = payload(BASE, self.D)
        for lags in ([], (), [True], [-1], [121], [1, 1], [1.0], {1}, "1", None, 1, [None]):
            with self.subTest(lags=lags):
                self.assert_rejected_before_run(p, lags=lags)

    def test_feature_cell_limit(self):
        series = [ser(issuer_id=f"i{i}") for i in range(500)]
        p = payload([], ["x"] * 5)
        self.assert_rejected_before_run(p, series=series, lags=list(range(81)))

    def test_record_values(self):
        for value in (10 ** 400, -(10 ** 400), float("inf"), float("-inf"), float("nan"),
                      True, False, "100", None):
            with self.subTest(value=repr(value)[:30]):
                # quarantined (no publication) and outside declared series: still rejected
                bad = rec("2024-03", value, None, issuer_id="other")
                self.assert_rejected_before_run(payload(BASE + [bad], self.D))
        missing = rec("2024-03", 1, "2024-04-10T08:00:00Z", issuer_id="other")
        del missing["value"]
        self.assert_rejected_before_run(payload(BASE + [missing], self.D))

    def test_validator_errors_become_fixed_input_error(self):
        secret = "SECRET-SOURCE-TEXT"
        cases = [
            dict(payload(BASE, self.D), mode=f"legacy-{secret}"),
            payload(BASE + [rec("2024-04", 1, "2024-05-10T08:00:00Z", seq=0, source=secret)], self.D),
            payload(BASE, ["2024-05-01T00:00:00Z", "2024-04-01T00:00:00Z"]),
            dict(payload(BASE, self.D), **{secret: 1}),
            payload(BASE, [f"2024-04-15 {secret}"]),
            payload(BASE, ["9999-12-31T23:59:59-23:59"]),
            payload(BASE + [rec("2024-03", 91, "2024-04-01T08:00:00Z", seq=2,
                                rid=BASE[2]["revision_id"])], self.D),
        ]
        messages = set()
        for p in cases:
            with self.subTest():
                with self.assertRaises(InputError) as ctx:
                    sample_momentum(p, [S], [0])
                exc = ctx.exception
                self.assertNotIn(secret, str(exc))
                self.assertIsNone(exc.__context__)
                self.assertIsNone(exc.__cause__)
                messages.add(str(exc))
        self.assertEqual(len(messages), 1)
        self.assertTrue(issubclass(InputError, ValueError))

    def test_unexpected_errors_propagate(self):
        for exc_type in (RuntimeError, TypeError, KeyError):
            with self.subTest(exc=exc_type.__name__):
                with mock.patch.object(sampling._validator, "run", side_effect=exc_type("boom")):
                    with self.assertRaises(exc_type) as ctx:
                        sample_momentum(payload(BASE, self.D), [S], [0])
                    self.assertNotIsInstance(ctx.exception, InputError)

    def test_validator_called_once_with_original_payload(self):
        p = payload(BASE, self.D)
        with mock.patch.object(sampling._validator, "run", wraps=validator.run) as run:
            sample_momentum(p, [S], [0])
        self.assertEqual(run.call_count, 1)
        self.assertIs(run.call_args.args[0], p)


if __name__ == "__main__":
    unittest.main()
