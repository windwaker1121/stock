"""Synthetic stdlib-unittest suite for split_audit.py.

No subprocess, no network. Temporary files only for inspect_file tests.
Not executed by the implementer; independent acceptance is done elsewhere.
"""

import ast
import contextlib
import copy
import datetime
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import split_audit  # noqa: E402
from split_audit import (  # noqa: E402
    SplitFailure, audit_document, inspect_file, parse_response, ROLES, PAIRS,
    MAX_BODY_BYTES,
)

FMT = "%Y-%m-%dT%H:%M:%S.%fZ"
T_CUT = "2024-01-01T00:00:00.000000Z"
S_CUT = "2024-02-01T00:00:00.000000Z"
ZERO_HASH = "0" * 64

REPORT_KEYS = {
    "schema", "status", "time_basis", "input_sha256", "records_count",
    "partition_counts", "cutoffs", "global_codes", "record_findings",
    "overlap_witnesses", "claims",
}
CLAIM_KEYS = {
    "evidence_independently_verified", "pit_verified",
    "holdout_unseen_verified", "training_executed", "execution_authorized",
}
RULE_CODES = [
    "missing_training_cutoff", "missing_selection_cutoff",
    "cutoff_order_invalid", "missing_decision_at",
    "missing_features_available_at", "missing_label_start_at",
    "missing_label_end_at", "missing_label_available_at",
    "feature_not_before_decision", "label_not_after_decision",
    "label_interval_nonpositive", "label_available_before_end",
    "train_decision_not_before_fit",
    "train_label_not_available_before_fit",
    "validation_decision_not_after_fit",
    "validation_decision_not_before_selection",
    "validation_label_not_available_before_selection",
    "test_decision_not_after_selection",
]


def shift(text, microseconds):
    value = datetime.datetime.strptime(text, FMT)
    return (value + datetime.timedelta(microseconds=microseconds)).strftime(
        FMT)


def day_ts(day):
    return shift("2025-01-01T00:00:00.000000Z", day * 86400 * 10 ** 6)


def date_ts(date_text):
    return date_text + "T00:00:00.000000Z"


def base_doc():
    with open(os.path.join(HERE, "fixture.json"), "r",
              encoding="utf-8") as handle:
        return json.load(handle)


def rec(doc, sample_id):
    for item in doc["records"]:
        if item["sample_id"] == sample_id:
            return item
    raise KeyError(sample_id)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def dump_doc(doc, **kwargs):
    return json.dumps(doc, **kwargs).encode("utf-8")


def finding_codes(report, sample_id):
    for item in report["record_findings"]:
        if item["sample_id"] == sample_id:
            return set(item["codes"])
    return set()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=True, allow_nan=False,
                      sort_keys=True, separators=(",", ":")) + "\n"


def interval_doc(spec, same_asset=False):
    """spec: role -> list of (start_ts, end_ts). Returns (doc, id->interval)."""
    prefix = {"train": "TR", "validation": "VA", "test": "TE"}
    records = []
    parts = {role: [] for role in ROLES}
    intervals = {}
    n = 0
    for role in ROLES:
        for index, (start, end) in enumerate(spec[role]):
            sample_id = "%s%d" % (prefix[role], index)
            decision = shift("2020-01-01T00:00:00.000000Z", n * 10 ** 6)
            records.append({
                "sample_id": sample_id,
                "asset_id": "AAA" if same_asset else "AS%d" % n,
                "decision_at": decision,
                "features_available_at": shift(decision, -10 ** 6),
                "label_start_at": start,
                "label_end_at": end,
                "label_available_at": end,
            })
            parts[role].append(sample_id)
            intervals[sample_id] = (start, end)
            n += 1
    doc = {
        "schema": "temporal-split-input/1",
        "time_basis": "caller-asserted",
        "training_cutoff": T_CUT,
        "selection_cutoff": S_CUT,
        "records": records,
        "partitions": parts,
    }
    return doc, intervals


def run_main(argv):
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = split_audit.main(argv)
    return code, out.getvalue(), err.getvalue()


class FailureMixin:
    def assertFailure(self, stage, code, func, *args):
        with self.assertRaises(SplitFailure) as ctx:
            func(*args)
        self.assertEqual((ctx.exception.stage, ctx.exception.code),
                         (stage, code))
        self.assertEqual(str(ctx.exception), "%s:%s" % (stage, code))


class ReportShapeTests(FailureMixin, unittest.TestCase):
    def test_fixture_is_consistent(self):
        doc = base_doc()
        self.assertEqual(set(doc.keys()), {
            "schema", "time_basis", "training_cutoff", "selection_cutoff",
            "records", "partitions"})
        self.assertNotIn("claims", doc)
        report = audit_document(doc)
        self.assertEqual(set(report.keys()), REPORT_KEYS)
        self.assertEqual(report["schema"], "temporal-split-report/1")
        self.assertEqual(report["status"], "consistent")
        self.assertEqual(report["time_basis"], "caller-asserted")
        self.assertIsNone(report["input_sha256"])
        self.assertEqual(report["records_count"], 3)
        self.assertEqual(report["partition_counts"],
                         {"train": 1, "validation": 1, "test": 1})
        self.assertEqual(report["cutoffs"], {
            "training_cutoff": T_CUT, "selection_cutoff": S_CUT})
        self.assertEqual(report["global_codes"], [])
        self.assertEqual(report["record_findings"], [])
        self.assertEqual(report["overlap_witnesses"], [])
        self.assertEqual(set(report["claims"].keys()), CLAIM_KEYS)
        self.assertTrue(all(v is False for v in report["claims"].values()))

    def test_claims_cannot_come_from_input(self):
        doc = base_doc()
        doc["claims"] = {name: True for name in CLAIM_KEYS}
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)

    def test_blocked_is_report_not_exception(self):
        doc = base_doc()
        doc["training_cutoff"] = None
        report = audit_document(doc)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["global_codes"], ["missing_training_cutoff"])

    def test_global_codes_sorted_and_findings_sorted(self):
        doc = base_doc()
        doc["training_cutoff"] = None
        doc["selection_cutoff"] = None
        rec(doc, "S003")["decision_at"] = None
        rec(doc, "S001")["label_end_at"] = None
        report = audit_document(doc)
        self.assertEqual(report["global_codes"],
                         ["missing_selection_cutoff",
                          "missing_training_cutoff"])
        self.assertEqual([f["sample_id"] for f in report["record_findings"]],
                         ["S001", "S003"])
        first = report["record_findings"][0]
        self.assertEqual(set(first.keys()),
                         {"sample_id", "asset_id", "role", "codes"})
        self.assertEqual(first["role"], "train")
        self.assertEqual(first["asset_id"], "A001")
        self.assertEqual(first["codes"], ["missing_label_end_at"])


class BoundaryTests(unittest.TestCase):
    def check(self, sample_id, field, anchor_func, code, expectations):
        for delta, expected in sorted(expectations.items()):
            doc = base_doc()
            anchor = anchor_func(doc)
            rec(doc, sample_id)[field] = shift(anchor, delta)
            report = audit_document(doc)
            self.assertEqual(
                code in finding_codes(report, sample_id), expected,
                (sample_id, field, code, delta))

    def test_feature_before_decision(self):
        for sid in ("S001", "S002", "S003"):
            self.check(sid, "features_available_at",
                       lambda d, s=sid: rec(d, s)["decision_at"],
                       "feature_not_before_decision",
                       {-1: False, 0: True, 1: True})

    def test_decision_before_label_start(self):
        for sid in ("S001", "S002", "S003"):
            self.check(sid, "label_start_at",
                       lambda d, s=sid: rec(d, s)["decision_at"],
                       "label_not_after_decision",
                       {-1: True, 0: True, 1: False})

    def test_label_interval_positive(self):
        for sid in ("S001", "S002", "S003"):
            self.check(sid, "label_end_at",
                       lambda d, s=sid: rec(d, s)["label_start_at"],
                       "label_interval_nonpositive",
                       {-1: True, 0: True, 1: False})

    def test_label_available_not_before_end(self):
        for sid in ("S001", "S002", "S003"):
            self.check(sid, "label_available_at",
                       lambda d, s=sid: rec(d, s)["label_end_at"],
                       "label_available_before_end",
                       {-1: True, 0: False, 1: False})

    def test_train_rules(self):
        self.check("S001", "decision_at", lambda d: d["training_cutoff"],
                   "train_decision_not_before_fit",
                   {-1: False, 0: True, 1: True})
        self.check("S001", "label_available_at",
                   lambda d: d["training_cutoff"],
                   "train_label_not_available_before_fit",
                   {-1: False, 0: True, 1: True})

    def test_validation_rules(self):
        self.check("S002", "decision_at", lambda d: d["training_cutoff"],
                   "validation_decision_not_after_fit",
                   {-1: True, 0: True, 1: False})
        self.check("S002", "decision_at", lambda d: d["selection_cutoff"],
                   "validation_decision_not_before_selection",
                   {-1: False, 0: True, 1: True})
        self.check("S002", "label_available_at",
                   lambda d: d["selection_cutoff"],
                   "validation_label_not_available_before_selection",
                   {-1: False, 0: True, 1: True})

    def test_test_rule(self):
        self.check("S003", "decision_at", lambda d: d["selection_cutoff"],
                   "test_decision_not_after_selection",
                   {-1: True, 0: True, 1: False})

    def test_test_label_may_be_late(self):
        doc = base_doc()
        rec(doc, "S003")["label_available_at"] = "2030-01-01T00:00:00.000000Z"
        self.assertEqual(audit_document(doc)["status"], "consistent")

    def test_cutoff_order(self):
        for delta, expected in ((-1, False), (0, True), (1, True)):
            doc = base_doc()
            doc["training_cutoff"] = shift(doc["selection_cutoff"], delta)
            report = audit_document(doc)
            self.assertEqual(
                "cutoff_order_invalid" in report["global_codes"], expected,
                delta)

    def test_missing_each_field_only_reports_missing(self):
        fields = ("decision_at", "features_available_at", "label_start_at",
                  "label_end_at", "label_available_at")
        for sid in ("S001", "S002", "S003"):
            for field in fields:
                doc = base_doc()
                rec(doc, sid)[field] = None
                report = audit_document(doc)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(finding_codes(report, sid),
                                 {"missing_" + field}, (sid, field))
                self.assertEqual(report["global_codes"], [])
                self.assertEqual(report["overlap_witnesses"], [])

    def test_missing_cutoff_individually(self):
        doc = base_doc()
        doc["selection_cutoff"] = None
        report = audit_document(doc)
        self.assertEqual(report["global_codes"], ["missing_selection_cutoff"])
        # Rules needing selection_cutoff are skipped, not invented.
        self.assertEqual(report["record_findings"], [])

    def test_null_label_endpoint_does_not_hide_other_overlap(self):
        doc = base_doc()
        rec(doc, "S002")["label_end_at"] = None
        report = audit_document(doc)
        self.assertEqual(report["status"], "blocked")


class TimestampTests(FailureMixin, unittest.TestCase):
    def with_training(self, value):
        doc = base_doc()
        doc["training_cutoff"] = value
        return doc

    def test_valid_timestamps(self):
        values = [
            date_ts("0001-01-01"), date_ts("9999-12-31"),
            "9999-12-31T23:59:59.999999Z", date_ts("2024-02-29"),
            date_ts("2000-02-29"), date_ts("2023-02-28"),
            "2024-01-01T23:59:59.000001Z",
        ]
        for value in values:
            report = audit_document(self.with_training(value))
            self.assertEqual(report["cutoffs"]["training_cutoff"], value)

    def test_invalid_timestamps(self):
        values = [
            "2024-01-01T00:00:00.000000+00:00",
            "2024-01-01T00:00:00.000000z",
            "2024-01-01T00:00:00Z",
            "2024-01-01T00:00:00.000Z",
            "2024-01-01T00:00:00.0000000Z",
            "2024-01-01 00:00:00.000000Z",
            "2024-01-01T00:00:00.000000",
            "2024-01-01T00:00:00.000000Z+01:00",
            "2024-01-01T24:00:00.000000Z",
            "2024-01-01T23:60:00.000000Z",
            "2024-01-01T23:59:60.000000Z",
            date_ts("0000-01-01"), date_ts("2024-00-01"),
            date_ts("2024-13-01"), date_ts("2024-01-00"),
            date_ts("2024-01-32"), date_ts("2023-02-29"),
            date_ts("1900-02-29"), date_ts("2024-04-31"),
            date_ts("2024-1-1"),
            date_ts("2024-01-01") + "\n",
            " " + date_ts("2024-01-01"),
            "２０２４-01-01T00:00:00.000000Z",
            "",
        ]
        for value in values:
            self.assertFailure("schema", "timestamp_invalid",
                               audit_document, self.with_training(value))

    def test_invalid_timestamp_in_record(self):
        doc = base_doc()
        rec(doc, "S002")["label_end_at"] = "2024-01-20"
        self.assertFailure("schema", "timestamp_invalid",
                           audit_document, doc)

    def test_non_string_timestamp_types(self):
        for value in (True, False, 0, 1, 1.5, [], {}):
            self.assertFailure("schema", "type_invalid", audit_document,
                               self.with_training(value))

    def test_str_subclass_timestamp_rejected(self):
        class MyStr(str):
            pass
        self.assertFailure("schema", "type_invalid", audit_document,
                           self.with_training(MyStr(T_CUT)))


class StructureTests(FailureMixin, unittest.TestCase):
    def test_top_level_shape(self):
        self.assertFailure("schema", "top_not_object", audit_document, [])
        self.assertFailure("schema", "top_not_object", audit_document, None)
        doc = base_doc()
        doc["extra"] = None
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)
        for key in list(base_doc().keys()):
            doc = base_doc()
            del doc[key]
            self.assertFailure("schema", "keys_mismatch",
                               audit_document, doc)

    def test_schema_and_basis(self):
        doc = base_doc()
        doc["schema"] = "temporal-split-input/2"
        self.assertFailure("schema", "schema_mismatch", audit_document, doc)
        doc = base_doc()
        doc["time_basis"] = "verified"
        self.assertFailure("schema", "time_basis_invalid",
                           audit_document, doc)
        doc = base_doc()
        doc["time_basis"] = None
        self.assertFailure("schema", "time_basis_invalid",
                           audit_document, doc)

    def test_record_keys(self):
        doc = base_doc()
        rec(doc, "S001")["note"] = "x"
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)
        doc = base_doc()
        del rec(doc, "S001")["asset_id"]
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)
        doc = base_doc()
        del rec(doc, "S003")["label_available_at"]
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)

    def test_partition_keys(self):
        doc = base_doc()
        doc["partitions"]["holdout"] = ["S001"]
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)
        doc = base_doc()
        del doc["partitions"]["test"]
        self.assertFailure("schema", "keys_mismatch", audit_document, doc)

    def test_id_rules(self):
        good = ["a", "A1", "0", "a.b-c_d", "x" * 64]
        for value in good:
            doc = base_doc()
            old = rec(doc, "S001")["sample_id"]
            rec(doc, "S001")["sample_id"] = value
            doc["partitions"]["train"] = [value]
            self.assertEqual(old, "S001")
            self.assertEqual(audit_document(doc)["records_count"], 3)
        bad = ["", "x" * 65, ".a", "-a", "_a", "a b", "a/b", "é",
               "１", "a\n", "a\u0000"]
        for value in bad:
            doc = base_doc()
            rec(doc, "S001")["sample_id"] = value
            doc["partitions"]["train"] = [value]
            self.assertFailure("schema", "id_invalid", audit_document, doc)

    def test_id_types(self):
        class MyStr(str):
            pass
        for value in (None, True, 1, [], {}, MyStr("S001")):
            doc = base_doc()
            rec(doc, "S001")["sample_id"] = value
            self.assertFailure("schema", "type_invalid", audit_document, doc)
            doc = base_doc()
            rec(doc, "S001")["asset_id"] = value
            self.assertFailure("schema", "type_invalid", audit_document, doc)
            doc = base_doc()
            doc["partitions"]["train"] = [value]
            self.assertFailure("schema", "type_invalid", audit_document, doc)

    def test_subclass_containers_rejected(self):
        class MyDict(dict):
            pass

        class MyList(list):
            pass
        self.assertFailure("schema", "top_not_object", audit_document,
                           MyDict(base_doc()))
        doc = base_doc()
        doc["records"] = MyList(doc["records"])
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        doc["partitions"] = MyDict(doc["partitions"])
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        doc["partitions"]["train"] = MyList(["S001"])
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        doc["records"][0] = MyDict(doc["records"][0])
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        doc["schema"] = type("S", (str,), {})("temporal-split-input/1")
        self.assertFailure("schema", "schema_mismatch", audit_document, doc)

    def test_records_container(self):
        doc = base_doc()
        doc["records"] = {}
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        doc["records"] = []
        self.assertFailure("schema", "records_count_invalid",
                           audit_document, doc)
        doc = base_doc()
        doc["records"][1] = None
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        doc["partitions"]["train"] = "S001"
        self.assertFailure("schema", "type_invalid", audit_document, doc)

    def test_duplicate_sample_id(self):
        doc = base_doc()
        rec(doc, "S002")["sample_id"] = "S001"
        self.assertFailure("schema", "duplicate_sample_id",
                           audit_document, doc)

    def test_asset_decision_duplicate(self):
        doc = base_doc()
        rec(doc, "S003")["decision_at"] = rec(doc, "S001")["decision_at"]
        self.assertFailure("schema", "duplicate_asset_decision",
                           audit_document, doc)

    def test_asset_decision_non_duplicates(self):
        doc = base_doc()
        # same decision, different asset: fine
        rec(doc, "S003")["decision_at"] = rec(doc, "S001")["decision_at"]
        rec(doc, "S003")["asset_id"] = "A009"
        self.assertEqual(set(audit_document(doc).keys()), REPORT_KEYS)
        # same asset, both decisions null: blocked, not rejected
        doc = base_doc()
        rec(doc, "S001")["decision_at"] = None
        rec(doc, "S003")["decision_at"] = None
        report = audit_document(doc)
        self.assertEqual(report["status"], "blocked")

    def test_partition_membership(self):
        doc = base_doc()
        doc["partitions"]["test"] = ["S003", "S999"]
        self.assertFailure("schema", "unknown_sample_id",
                           audit_document, doc)

        doc = base_doc()
        doc["records"].append(dict(rec(doc, "S003"), sample_id="S004",
                                   asset_id="A004"))
        self.assertFailure("schema", "coverage_mismatch",
                           audit_document, doc)

        doc = base_doc()
        doc["partitions"]["train"] = ["S001", "S001"]
        self.assertFailure("schema", "role_duplicate_id",
                           audit_document, doc)

        doc = base_doc()
        doc["partitions"]["validation"] = ["S002", "S001"]
        self.assertFailure("schema", "role_overlap", audit_document, doc)

        for role in ROLES:
            doc = base_doc()
            moved = doc["partitions"][role]
            doc["partitions"][role] = []
            other = "train" if role != "train" else "validation"
            doc["partitions"][other] = doc["partitions"][other] + moved
            self.assertFailure("schema", "role_empty", audit_document, doc)

    def test_late_invalid_rejects_whole_input(self):
        doc = base_doc()
        doc["training_cutoff"] = None  # would be blocked
        doc["records"][-1]["label_available_at"] = "bad"
        self.assertFailure("schema", "timestamp_invalid",
                           audit_document, doc)
        doc = base_doc()
        rec(doc, "S001")["label_end_at"] = None
        doc["records"][-1]["asset_id"] = 5
        self.assertFailure("schema", "type_invalid", audit_document, doc)
        doc = base_doc()
        rec(doc, "S001")["label_end_at"] = None
        doc["partitions"]["test"] = ["S003", "S404"]
        self.assertFailure("schema", "unknown_sample_id",
                           audit_document, doc)

    def test_record_count_limits(self):
        def big(n):
            records = []
            parts = {role: [] for role in ROLES}
            for i in range(n):
                sid = "S%05d" % i
                role = ROLES[i % 3]
                records.append({
                    "sample_id": sid, "asset_id": "A%05d" % i,
                    "decision_at": "2023-06-01T00:00:00.000000Z",
                    "features_available_at": "2023-05-31T00:00:00.000000Z",
                    "label_start_at": "2023-06-02T00:00:00.000000Z",
                    "label_end_at": "2023-06-10T00:00:00.000000Z",
                    "label_available_at": "2023-06-11T00:00:00.000000Z",
                })
                parts[role].append(sid)
            return {
                "schema": "temporal-split-input/1",
                "time_basis": "caller-asserted",
                "training_cutoff": T_CUT, "selection_cutoff": S_CUT,
                "records": records, "partitions": parts,
            }
        report = audit_document(big(10000))
        self.assertEqual(report["records_count"], 10000)
        self.assertEqual(report["partition_counts"],
                         {"train": 3334, "validation": 3333, "test": 3333})
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(len(report["overlap_witnesses"]), 3)
        self.assertFailure("schema", "records_count_invalid",
                           audit_document, big(10001))


class OverlapTests(unittest.TestCase):
    def witnesses(self, spec, **kwargs):
        doc, _ = interval_doc(spec, **kwargs)
        return audit_document(doc)["overlap_witnesses"]

    def test_touching_endpoints_overlap(self):
        a = day_ts(0)
        b = day_ts(5)
        c = day_ts(9)
        spec = {"train": [(a, b)], "validation": [(b, c)],
                "test": [(day_ts(20), day_ts(21))]}
        found = self.witnesses(spec)
        self.assertEqual(found, [{
            "roles": ["train", "validation"],
            "sample_ids": ["TR0", "VA0"],
            "intersection_start": b, "intersection_end": b}])

    def test_one_microsecond_gap_does_not_overlap(self):
        a = day_ts(0)
        b = day_ts(5)
        spec = {"train": [(a, b)], "validation": [(shift(b, 1), day_ts(9))],
                "test": [(day_ts(20), day_ts(21))]}
        self.assertEqual(self.witnesses(spec), [])
        spec["validation"] = [(shift(b, -1), day_ts(9))]
        found = self.witnesses(spec)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["intersection_start"], shift(b, -1))
        self.assertEqual(found[0]["intersection_end"], b)

    def test_cross_asset_and_same_asset(self):
        spec = {"train": [(day_ts(0), day_ts(3))],
                "validation": [(day_ts(2), day_ts(4))],
                "test": [(day_ts(10), day_ts(11))]}
        self.assertEqual(len(self.witnesses(spec, same_asset=False)), 1)
        self.assertEqual(len(self.witnesses(spec, same_asset=True)), 1)

    def test_within_role_overlap_is_not_a_witness(self):
        spec = {"train": [(day_ts(0), day_ts(5)), (day_ts(2), day_ts(6))],
                "validation": [(day_ts(10), day_ts(11)),
                               (day_ts(10), day_ts(12))],
                "test": [(day_ts(20), day_ts(21))]}
        self.assertEqual(self.witnesses(spec), [])

    def test_all_three_pairs_in_fixed_order(self):
        spec = {"train": [(day_ts(0), day_ts(10))],
                "validation": [(day_ts(5), day_ts(15))],
                "test": [(day_ts(8), day_ts(20))]}
        found = self.witnesses(spec)
        self.assertEqual([w["roles"] for w in found],
                         [list(p) for p in PAIRS])
        self.assertEqual(found[0]["sample_ids"], ["TR0", "VA0"])
        self.assertEqual(found[1]["sample_ids"], ["TR0", "TE0"])
        self.assertEqual(found[2]["sample_ids"], ["VA0", "TE0"])
        self.assertEqual(found[0]["intersection_start"], day_ts(5))
        self.assertEqual(found[0]["intersection_end"], day_ts(10))
        self.assertEqual(found[2]["intersection_start"], day_ts(8))
        self.assertEqual(found[2]["intersection_end"], day_ts(15))

    def test_deterministic_first_witness_after_sorting(self):
        spec = {"train": [(day_ts(5), day_ts(8)), (day_ts(0), day_ts(3))],
                "validation": [(day_ts(7), day_ts(9)), (day_ts(3), day_ts(4))],
                "test": [(day_ts(30), day_ts(31))]}
        found = self.witnesses(spec)
        # sorted train: (0,3)=TR1,(5,8)=TR0 ; validation: (3,4)=VA1,(7,9)=VA0
        self.assertEqual(found[0]["sample_ids"], ["TR1", "VA1"])
        self.assertEqual(found[0]["intersection_start"], day_ts(3))
        self.assertEqual(found[0]["intersection_end"], day_ts(3))

    def test_ties_break_by_sample_id(self):
        same = (day_ts(0), day_ts(2))
        spec = {"train": [same, same], "validation": [same, same],
                "test": [(day_ts(30), day_ts(31))]}
        found = self.witnesses(spec)
        self.assertEqual(found[0]["sample_ids"], ["TR0", "VA0"])

    def test_nonpositive_and_null_intervals_do_not_make_witnesses(self):
        p = day_ts(5)
        spec = {"train": [(p, p)], "validation": [(p, p)],
                "test": [(day_ts(30), day_ts(31))]}
        doc, _ = interval_doc(spec)
        report = audit_document(doc)
        self.assertEqual(report["overlap_witnesses"], [])
        self.assertEqual(report["status"], "blocked")
        self.assertIn("label_interval_nonpositive",
                      finding_codes(report, "TR0"))
        # Reversed interval is excluded too.
        spec = {"train": [(day_ts(6), day_ts(2))],
                "validation": [(day_ts(3), day_ts(4))],
                "test": [(day_ts(30), day_ts(31))]}
        self.assertEqual(self.witnesses(spec), [])
        # Null endpoint: excluded from overlap, still blocked.
        doc, _ = interval_doc({"train": [(day_ts(0), day_ts(5))],
                               "validation": [(day_ts(1), day_ts(2))],
                               "test": [(day_ts(30), day_ts(31))]})
        doc["records"][1]["label_end_at"] = None
        report = audit_document(doc)
        self.assertEqual(report["overlap_witnesses"], [])
        self.assertEqual(report["status"], "blocked")

    def test_overlap_blocks_otherwise_clean_input(self):
        doc = base_doc()
        rec(doc, "S002")["label_start_at"] = rec(doc, "S001")["label_start_at"]
        rec(doc, "S002")["label_end_at"] = rec(doc, "S001")["label_end_at"]
        rec(doc, "S002")["label_available_at"] = rec(
            doc, "S001")["label_available_at"]
        report = audit_document(doc)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(len(report["overlap_witnesses"]), 1)

    def test_bruteforce_oracle(self):
        rng = random.Random(20260101)
        for _ in range(400):
            spec_days = {
                role: [(rng.randint(0, 8), rng.randint(0, 8))
                       for _ in range(rng.randint(1, 5))]
                for role in ROLES}
            spec = {role: [(day_ts(s), day_ts(e)) for s, e in items]
                    for role, items in spec_days.items()}
            doc, by_id = interval_doc(spec)
            days_by_id = {}
            for role, prefix in (("train", "TR"), ("validation", "VA"),
                                 ("test", "TE")):
                for index, pair in enumerate(spec_days[role]):
                    days_by_id["%s%d" % (prefix, index)] = pair
            report = audit_document(doc)
            got = {tuple(w["roles"]): w for w in report["overlap_witnesses"]}
            for role_a, role_b in PAIRS:
                expected = False
                for s1, e1 in spec_days[role_a]:
                    for s2, e2 in spec_days[role_b]:
                        if s1 < e1 and s2 < e2:
                            lo = max(s1, s2)
                            hi = min(e1, e2)
                            if lo <= hi:
                                expected = True
                self.assertEqual(expected, (role_a, role_b) in got,
                                 (spec_days, role_a, role_b))
                if expected:
                    witness = got[(role_a, role_b)]
                    x, y = witness["sample_ids"]
                    s1, e1 = days_by_id[x]
                    s2, e2 = days_by_id[y]
                    self.assertTrue(s1 < e1 and s2 < e2)
                    self.assertEqual(witness["intersection_start"],
                                     day_ts(max(s1, s2)))
                    self.assertEqual(witness["intersection_end"],
                                     day_ts(min(e1, e2)))
                    self.assertLessEqual(max(s1, s2), min(e1, e2))


class InvarianceTests(unittest.TestCase):
    def random_docs(self):
        rng = random.Random(77)
        for _ in range(60):
            spec = {
                role: [(day_ts(rng.randint(0, 6)), day_ts(rng.randint(0, 9)))
                       for _ in range(rng.randint(1, 4))]
                for role in ROLES}
            doc, _ = interval_doc(spec, same_asset=rng.random() < 0.5)
            if rng.random() < 0.5:
                doc["records"][rng.randrange(len(doc["records"]))][
                    "decision_at"] = None
            yield doc

    def test_permutation_does_not_change_report(self):
        rng = random.Random(5)
        docs = list(self.random_docs()) + [base_doc()]
        for doc in docs:
            expected = audit_document(doc)
            for _ in range(3):
                other = copy.deepcopy(doc)
                rng.shuffle(other["records"])
                for role in ROLES:
                    rng.shuffle(other["partitions"][role])
                self.assertEqual(audit_document(other), expected)

    def test_input_not_mutated(self):
        for doc in list(self.random_docs()) + [base_doc()]:
            snapshot = copy.deepcopy(doc)
            audit_document(doc)
            self.assertEqual(doc, snapshot)
            self.assertEqual([r["sample_id"] for r in doc["records"]],
                             [r["sample_id"] for r in snapshot["records"]])

    def test_no_shared_mutable_objects(self):
        doc = base_doc()
        doc["training_cutoff"] = None
        first = audit_document(doc)
        second = audit_document(doc)
        self.assertEqual(first, second)
        for key in ("claims", "partition_counts", "cutoffs", "global_codes",
                    "record_findings", "overlap_witnesses"):
            self.assertIsNot(first[key], second[key])
        pristine = copy.deepcopy(second)
        first["claims"]["pit_verified"] = True
        first["global_codes"].append("x")
        first["partition_counts"]["train"] = 99
        first["record_findings"].append({})
        self.assertEqual(audit_document(doc), pristine)
        self.assertIs(doc["partitions"]["train"], doc["partitions"]["train"])
        self.assertIsNot(first["record_findings"], doc["records"])


class ParseResponseTests(FailureMixin, unittest.TestCase):
    def test_matches_audit_with_hash(self):
        doc = base_doc()
        raw = dump_doc(doc)
        report = parse_response(raw, sha(raw))
        expected = audit_document(doc)
        expected["input_sha256"] = sha(raw)
        self.assertEqual(report, expected)
        self.assertEqual(report["input_sha256"], sha(raw))

    def test_different_bytes_only_change_hash(self):
        doc = base_doc()
        raw1 = dump_doc(doc)
        raw2 = dump_doc(doc, indent=3, sort_keys=True)
        raw3 = dump_doc(doc, ensure_ascii=False) + b"\n\n"
        self.assertEqual(len({raw1, raw2, raw3}), 3)
        reports = [parse_response(r, sha(r)) for r in (raw1, raw2, raw3)]
        hashes = [r.pop("input_sha256") for r in reports]
        self.assertEqual(len(set(hashes)), 3)
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0], reports[2])

    def test_argument_validation(self):
        raw = dump_doc(base_doc())
        good = sha(raw)
        for bad_raw in ("text", bytearray(raw), memoryview(raw), None,
                        type("B", (bytes,), {})(raw)):
            self.assertFailure("arguments", "invalid_raw",
                               parse_response, bad_raw, good)
        for bad_hash in (good.upper(), good[:63], good + "0", "g" * 64, "",
                         None, 5, good.encode(), " " + good[1:]):
            self.assertFailure("arguments", "invalid_hash",
                               parse_response, raw, bad_hash)
        self.assertFailure("arguments", "invalid_hash",
                           parse_response, b"", "zz")

    def test_size_bounds(self):
        self.assertFailure("body", "empty_body",
                           parse_response, b"", ZERO_HASH)
        self.assertFailure("body", "body_too_large", parse_response,
                           b" " * (MAX_BODY_BYTES + 1), ZERO_HASH)
        raw = dump_doc(base_doc())
        padded = raw + b" " * (MAX_BODY_BYTES - len(raw))
        self.assertEqual(len(padded), MAX_BODY_BYTES)
        report = parse_response(padded, sha(padded))
        self.assertEqual(report["status"], "consistent")

    def test_hash_checked_before_decode_and_parse(self):
        bad_utf8 = b"\xff\xfe\xfa"
        self.assertFailure("body", "hash_mismatch",
                           parse_response, bad_utf8, ZERO_HASH)
        self.assertFailure("decode", "invalid_utf8",
                           parse_response, bad_utf8, sha(bad_utf8))
        broken_json = b"{"
        self.assertFailure("body", "hash_mismatch",
                           parse_response, broken_json, ZERO_HASH)
        self.assertFailure("json", "json_invalid",
                           parse_response, broken_json, sha(broken_json))
        raw = dump_doc(base_doc())
        self.assertFailure("body", "hash_mismatch",
                           parse_response, raw, sha(raw + b" "))

    def test_bom_rejected(self):
        raw = b"\xef\xbb\xbf" + dump_doc(base_doc())
        self.assertFailure("decode", "bom_present",
                           parse_response, raw, sha(raw))

    def parse_text(self, text):
        raw = text.encode("utf-8")
        return parse_response(raw, sha(raw))

    def test_json_rejections(self):
        text = json.dumps(base_doc())
        cutoff = '"training_cutoff": "%s"' % T_CUT
        self.assertIn(cutoff, text)
        for token in ("NaN", "Infinity", "-Infinity"):
            self.assertFailure(
                "json", "nonfinite_constant", self.parse_text,
                text.replace(cutoff, '"training_cutoff": ' + token))
        for token in ("1", "-0", "1.5", "1e5", "0"):
            self.assertFailure(
                "json", "numeric_token", self.parse_text,
                text.replace(cutoff, '"training_cutoff": ' + token))
        self.assertFailure("json", "numeric_token", self.parse_text, "1")
        self.assertFailure(
            "json", "duplicate_key", self.parse_text,
            '{"schema":"a","schema":"b"}')
        self.assertFailure(
            "json", "duplicate_key", self.parse_text,
            text.replace('"asset_id": "A002"',
                         '"asset_id": "A002", "asset_id": "A002"'))
        self.assertFailure("body", "empty_body", self.parse_text, "")
        self.assertFailure("json", "json_invalid", self.parse_text, "   ")
        self.assertFailure("json", "json_invalid", self.parse_text, "{")
        self.assertFailure("json", "json_invalid", self.parse_text,
                           text + " trailing")

    def test_bool_is_schema_rejection_not_json(self):
        text = json.dumps(base_doc()).replace(
            '"training_cutoff": "%s"' % T_CUT, '"training_cutoff": true')
        self.assertFailure("schema", "type_invalid", self.parse_text, text)

    def test_deep_nesting(self):
        self.assertFailure("json", "nesting_too_deep", self.parse_text,
                           "[" * 200000 + "]" * 200000)
        self.assertFailure("json", "nesting_too_deep", self.parse_text,
                           '{"a":' * 100000 + "1" + "}" * 100000)
        shallow_bad = '{"schema": [[[[[[[[1]]]]]]]]}'
        self.assertFailure("json", "numeric_token", self.parse_text,
                           shallow_bad)

    def test_unicode_handling(self):
        doc = base_doc()
        doc["partitions"]["train"] = ["\ud800"]
        raw = json.dumps(doc).encode("ascii")
        self.assertIn(b"\\ud800", raw)
        self.assertFailure("json", "invalid_unicode",
                           parse_response, raw, sha(raw))
        doc = base_doc()
        doc["\udc00"] = None
        raw = json.dumps(doc).encode("ascii")
        self.assertFailure("json", "invalid_unicode",
                           parse_response, raw, sha(raw))
        doc = base_doc()
        rec(doc, "S001")["asset_id"] = "\ud800"
        raw = json.dumps(doc).encode("ascii")
        self.assertFailure("json", "invalid_unicode",
                           parse_response, raw, sha(raw))
        doc = base_doc()
        rec(doc, "S001")["asset_id"] = "é"
        self.assertFailure("schema", "id_invalid", self.parse_text,
                           json.dumps(doc, ensure_ascii=False))
        self.assertFailure("schema", "id_invalid", self.parse_text,
                           json.dumps(doc, ensure_ascii=True))
        doc = base_doc()
        doc["é"] = None
        self.assertFailure("schema", "keys_mismatch", self.parse_text,
                           json.dumps(doc, ensure_ascii=False))

    def test_schema_rejection_through_parse(self):
        self.assertFailure("schema", "top_not_object", self.parse_text, "[]")
        self.assertFailure("schema", "top_not_object", self.parse_text,
                           "null")
        self.assertFailure("schema", "top_not_object", self.parse_text,
                           '"text"')
        doc = base_doc()
        doc["partitions"]["test"] = []
        self.assertFailure("schema", "role_empty", self.parse_text,
                           json.dumps(doc))

    def test_late_invalid_row_after_blocked_rows(self):
        doc = base_doc()
        doc["training_cutoff"] = None
        rec(doc, "S001")["label_end_at"] = None
        doc["records"][-1]["decision_at"] = "2024-13-01T00:00:00.000000Z"
        self.assertFailure("schema", "timestamp_invalid", self.parse_text,
                           json.dumps(doc))


class InspectFileTests(FailureMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def write(self, name, raw):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as handle:
            handle.write(raw)
        return path

    def test_reads_regular_file_with_single_open(self):
        raw = dump_doc(base_doc())
        path = self.write("in.json", raw)
        real_open = os.open
        calls = []

        def spy(*args, **kwargs):
            calls.append(args)
            return real_open(*args, **kwargs)

        with mock.patch.object(os, "open", spy), \
                mock.patch.object(os, "stat", side_effect=AssertionError), \
                mock.patch.object(os, "lstat", side_effect=AssertionError):
            report = inspect_file(path, sha(raw))
        self.assertEqual(len(calls), 1)
        flags = calls[0][1]
        self.assertTrue(flags & os.O_NOFOLLOW)
        self.assertTrue(flags & os.O_NONBLOCK)
        self.assertEqual(report["status"], "consistent")
        self.assertEqual(report["input_sha256"], sha(raw))

    def test_arguments_validated_before_open(self):
        good = ZERO_HASH
        with mock.patch.object(os, "open", side_effect=AssertionError):
            for bad in (123, None, b"x", "", "a\0b"):
                self.assertFailure("arguments", "invalid_path",
                                   inspect_file, bad, good)
            for bad in ("zz", "A" * 64, None, 1):
                self.assertFailure("arguments", "invalid_hash",
                                   inspect_file, "x", bad)

    def test_open_failures(self):
        self.assertFailure("source_file", "open_failed", inspect_file,
                           os.path.join(self.dir, "missing"), ZERO_HASH)
        target = self.write("t.json", b"{}")
        link = os.path.join(self.dir, "link.json")
        os.symlink(target, link)
        self.assertFailure("source_file", "open_failed", inspect_file,
                           link, ZERO_HASH)

    def test_not_regular(self):
        self.assertFailure("source_file", "not_regular_file", inspect_file,
                           self.dir, ZERO_HASH)
        if hasattr(os, "mkfifo"):
            fifo = os.path.join(self.dir, "fifo")
            os.mkfifo(fifo)
            self.assertFailure("source_file", "not_regular_file",
                               inspect_file, fifo, ZERO_HASH)

    def test_size_and_hash(self):
        empty = self.write("empty.json", b"")
        self.assertFailure("body", "empty_body", inspect_file,
                           empty, ZERO_HASH)
        big = os.path.join(self.dir, "big.json")
        with open(big, "wb") as handle:
            handle.truncate(MAX_BODY_BYTES + 1)
        self.assertFailure("body", "body_too_large", inspect_file,
                           big, ZERO_HASH)
        raw = dump_doc(base_doc())
        path = self.write("in.json", raw)
        self.assertFailure("body", "hash_mismatch", inspect_file,
                           path, ZERO_HASH)

    def test_read_errors_are_labelled(self):
        raw = dump_doc(base_doc())
        path = self.write("in.json", raw)
        with mock.patch.object(os, "read", side_effect=OSError("boom")):
            self.assertFailure("source_file", "read_failed", inspect_file,
                               path, sha(raw))
        with mock.patch.object(os, "fstat", side_effect=OSError("boom")):
            self.assertFailure("source_file", "read_failed", inspect_file,
                               path, sha(raw))

    def test_file_descriptor_closed_on_error(self):
        raw = dump_doc(base_doc())
        path = self.write("in.json", raw)
        real_open = os.open
        real_close = os.close
        opened = []
        closed = []

        def spy_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        def spy_close(fd):
            closed.append(fd)
            return real_close(fd)

        with mock.patch.object(os, "open", spy_open), \
                mock.patch.object(os, "close", spy_close):
            self.assertFailure("body", "hash_mismatch", inspect_file,
                               path, ZERO_HASH)
        self.assertEqual(opened, closed)
        self.assertEqual(len(opened), 1)


class FakeOut:
    def write(self, _text):
        raise OSError("closed")

    def flush(self):
        raise OSError("closed")


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def write(self, name, raw):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as handle:
            handle.write(raw)
        return path

    def error_of(self, text):
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 1)
        data = json.loads(text)
        self.assertEqual(set(data.keys()),
                         {"schema", "command", "status", "stage", "code"})
        self.assertEqual(data["schema"], "temporal-split-error/1")
        self.assertEqual(data["status"], "error")
        self.assertEqual(split_audit.CODE_STAGE.get(data["code"]),
                         data["stage"])
        return data

    def test_help(self):
        code, out, err = run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage", out)
        self.assertEqual(err, "")

    def test_help_reads_no_input_or_env(self):
        class Exploding:
            def __getattr__(self, name):
                raise AssertionError("environ touched")

            def __getitem__(self, key):
                raise AssertionError("environ touched")

            def get(self, *args):
                raise AssertionError("environ touched")

            def __contains__(self, key):
                raise AssertionError("environ touched")

            def __iter__(self):
                raise AssertionError("environ touched")

        with mock.patch.object(os, "environ", Exploding()), \
                mock.patch.object(os, "getenv", side_effect=AssertionError), \
                mock.patch.object(os, "open", side_effect=AssertionError), \
                mock.patch("builtins.open", side_effect=AssertionError):
            code, out, err = run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_main_default_argv(self):
        with mock.patch.object(sys, "argv", ["split_audit.py", "--help"]):
            code, out, err = run_main(None)
        self.assertEqual(code, 0)
        self.assertIn("usage", out)

    def test_help_output_failure(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(FakeOut()), \
                contextlib.redirect_stderr(err):
            code = split_audit.main(["--help"])
        self.assertEqual(code, 4)
        self.assertEqual(self.error_of(err.getvalue())["code"],
                         "output_failed")

    def test_argument_rejections(self):
        h = ZERO_HASH
        cases = [
            [], ["-h"], ["--help", "--help"], ["--help", "x"],
            ["inspect"], ["inspect", "--help"],
            ["inspect", "--input", "p"],
            ["inspect", "--expected-sha256", h],
            ["inspect", "--input", "p", "--input", "q"],
            ["inspect", "--expected-sha256", h, "--expected-sha256", h],
            ["inspect", "--input", "p", "--expected-sha256", h, "extra"],
            ["inspect", "--input=p", "--expected-sha256", h],
            ["inspect", "--input", "p", "--expected-sha256=" + h],
            ["inspect", "--inp", "p", "--expected-sha256", h],
            ["inspect", "--input", "p", "--other", h],
            ["inspect", "--input", "p", "--expected-sha256", h, "--help"],
            ["other", "--input", "p", "--expected-sha256", h],
            ["--input", "p", "--expected-sha256", h],
            [None], [5], "inspect", ("--help", "x"),
        ]
        for argv in cases:
            code, out, err = run_main(argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(out, "", argv)
            data = self.error_of(err)
            self.assertEqual(data["stage"], "arguments")
            self.assertEqual(data["code"], "invalid_arguments")
            expect_inspect = (isinstance(argv, (list, tuple)) and
                              len(argv) > 0 and
                              all(type(a) is str for a in argv) and
                              argv[0] == "inspect")
            self.assertEqual(data["command"],
                             "inspect" if expect_inspect else None, argv)

    def test_option_order_free(self):
        raw = dump_doc(base_doc())
        path = self.write("in.json", raw)
        code1, out1, _ = run_main(
            ["inspect", "--input", path, "--expected-sha256", sha(raw)])
        code2, out2, _ = run_main(
            ["inspect", "--expected-sha256", sha(raw), "--input", path])
        self.assertEqual((code1, code2), (0, 0))
        self.assertEqual(out1, out2)

    def test_exit_0_consistent_canonical(self):
        doc = base_doc()
        raw = dump_doc(doc)
        path = self.write("in.json", raw)
        code, out, err = run_main(
            ["inspect", "--input", path, "--expected-sha256", sha(raw)])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        expected = audit_document(doc)
        expected["input_sha256"] = sha(raw)
        self.assertEqual(out, canonical(expected))
        self.assertTrue(out.isascii())
        self.assertEqual(json.loads(out)["status"], "consistent")

    def test_exit_3_blocked(self):
        doc = base_doc()
        doc["training_cutoff"] = None
        raw = dump_doc(doc)
        path = self.write("in.json", raw)
        code, out, err = run_main(
            ["inspect", "--input", path, "--expected-sha256", sha(raw)])
        self.assertEqual(code, 3)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out)["status"], "blocked")

    def test_exit_2_rejections_mask_details(self):
        raw = dump_doc(base_doc())
        path = self.write("secret-name-in.json", raw)
        cases = [
            (["inspect", "--input", path, "--expected-sha256", "xyz"],
             "arguments", "invalid_hash"),
            (["inspect", "--input", os.path.join(self.dir, "nope"),
              "--expected-sha256", sha(raw)], "source_file", "open_failed"),
            (["inspect", "--input", path, "--expected-sha256", ZERO_HASH],
             "body", "hash_mismatch"),
        ]
        bad = b"\xff\xfe"
        bad_path = self.write("bad.bin", bad)
        cases.append((["inspect", "--input", bad_path,
                       "--expected-sha256", sha(bad)],
                      "decode", "invalid_utf8"))
        broken = b'{"secret_value_here":'
        broken_path = self.write("broken.json", broken)
        cases.append((["inspect", "--input", broken_path,
                       "--expected-sha256", sha(broken)],
                      "json", "json_invalid"))
        doc = base_doc()
        doc["partitions"]["test"] = []
        schema_raw = dump_doc(doc)
        schema_path = self.write("schema.json", schema_raw)
        cases.append((["inspect", "--input", schema_path,
                       "--expected-sha256", sha(schema_raw)],
                      "schema", "role_empty"))
        for argv, stage, code_label in cases:
            code, out, err = run_main(argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(out, "", argv)
            data = self.error_of(err)
            self.assertEqual((data["stage"], data["code"]),
                             (stage, code_label))
            self.assertEqual(data["command"], "inspect")
            self.assertNotIn(self.dir, err)
            self.assertNotIn("secret", err)

    def run_with_inspect_effect(self, effect):
        argv = ["inspect", "--input", "p", "--expected-sha256", ZERO_HASH]
        with mock.patch.object(split_audit, "inspect_file",
                               side_effect=effect):
            return run_main(argv)

    def test_exit_4_unexpected_masked(self):
        code, out, err = self.run_with_inspect_effect(
            RuntimeError("secret-token /etc/passwd"))
        self.assertEqual(code, 4)
        self.assertEqual(out, "")
        data = self.error_of(err)
        self.assertEqual((data["stage"], data["code"]),
                         ("internal", "unexpected_error"))
        self.assertNotIn("secret", err)
        self.assertNotIn("passwd", err)

    def test_exit_130_real_keyboard_interrupt(self):
        code, out, err = self.run_with_inspect_effect(KeyboardInterrupt())
        self.assertEqual(code, 130)
        self.assertEqual(out, "")
        data = self.error_of(err)
        self.assertEqual((data["stage"], data["code"]),
                         ("interrupt", "keyboard_interrupt"))

    def test_forged_interrupt_failure_is_not_130(self):
        code, out, err = self.run_with_inspect_effect(
            SplitFailure("interrupt", "keyboard_interrupt"))
        self.assertEqual(code, 4)
        data = self.error_of(err)
        self.assertEqual(data["stage"], "internal")

    def test_mismatched_labels_sanitized(self):
        failure = SplitFailure("schema", "hash_mismatch")
        self.assertEqual((failure.stage, failure.code),
                         ("internal", "unknown_failure_label"))
        code, out, err = self.run_with_inspect_effect(failure)
        self.assertEqual(code, 4)
        data = self.error_of(err)
        self.assertEqual((data["stage"], data["code"]),
                         ("internal", "unknown_failure_label"))

        class Evil(SplitFailure):
            @property
            def stage(self):
                return "schema"

            @property
            def code(self):
                return "hash_mismatch"

        code, out, err = self.run_with_inspect_effect(Evil("body", "x"))
        self.assertEqual(code, 4)
        data = self.error_of(err)
        self.assertEqual((data["stage"], data["code"]),
                         ("internal", "unknown_failure_label"))
        for stage, label in (("x" * 3, "y"), (None, None), (1, 2),
                             ("schema", None)):
            failure = SplitFailure(stage, label)
            self.assertEqual((failure.stage, failure.code),
                             ("internal", "unknown_failure_label"))

    def test_exit_code_comes_from_stage_not_exception(self):
        failure = SplitFailure("schema", "type_invalid")
        failure.exit_code = 0
        failure.exit = 0
        code, out, err = self.run_with_inspect_effect(failure)
        self.assertEqual(code, 2)
        self.assertEqual(self.error_of(err)["code"], "type_invalid")
        for stage, label in (("arguments", "invalid_hash"),
                             ("source_file", "open_failed"),
                             ("body", "empty_body"),
                             ("decode", "bom_present"),
                             ("json", "json_invalid"),
                             ("schema", "role_empty")):
            code, _, _ = self.run_with_inspect_effect(
                SplitFailure(stage, label))
            self.assertEqual(code, 2, (stage, label))
        code, _, err = self.run_with_inspect_effect(
            SplitFailure("output", "output_failed"))
        self.assertEqual(code, 4)

    def test_unknown_report_status_is_internal_error(self):
        code, out, err = self.run_with_inspect_effect(
            lambda *a: {"status": "weird"})
        self.assertEqual(code, 4)
        self.assertEqual(out, "")
        self.assertEqual(self.error_of(err)["code"], "unexpected_error")

    def test_stdout_failure_exit_4(self):
        raw = dump_doc(base_doc())
        path = self.write("in.json", raw)
        err = io.StringIO()
        with contextlib.redirect_stdout(FakeOut()), \
                contextlib.redirect_stderr(err):
            code = split_audit.main(
                ["inspect", "--input", path, "--expected-sha256", sha(raw)])
        self.assertEqual(code, 4)
        data = self.error_of(err.getvalue())
        self.assertEqual((data["stage"], data["code"]),
                         ("output", "output_failed"))
        self.assertEqual(data["command"], "inspect")

    def test_stdout_failure_on_blocked_also_4(self):
        doc = base_doc()
        doc["training_cutoff"] = None
        raw = dump_doc(doc)
        path = self.write("in.json", raw)
        err = io.StringIO()
        with contextlib.redirect_stdout(FakeOut()), \
                contextlib.redirect_stderr(err):
            code = split_audit.main(
                ["inspect", "--input", path, "--expected-sha256", sha(raw)])
        self.assertEqual(code, 4)


class StaticTests(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(HERE, name), "r", encoding="utf-8") as handle:
            return handle.read()

    def test_module_is_stdlib_only_and_pure(self):
        tree = ast.parse(self.read("split_audit.py"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertLessEqual(imported,
                             {"hashlib", "json", "os", "re", "stat", "sys"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree)
                 if isinstance(n, ast.Attribute)}
        self.assertNotIn("float", names)
        self.assertNotIn("eval", names)
        self.assertNotIn("exec", names)
        self.assertFalse(attrs & {"environ", "getenv", "putenv", "system",
                                  "popen", "urandom"})

    def test_dockerfile_static(self):
        expected = [
            "FROM python:3.11.16-slim-trixie@sha256:"
            "e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e",
            "ENV PYTHONDONTWRITEBYTECODE=1",
            "WORKDIR /app",
            "COPY split_audit.py /app/split_audit.py",
            "USER 1000:1000",
            'ENTRYPOINT ["python", "-I", "-B", "/app/split_audit.py"]',
            'CMD ["--help"]',
        ]
        lines = [l for l in self.read("Dockerfile").splitlines() if l.strip()]
        self.assertEqual(lines, expected)
        text = self.read("Dockerfile")
        self.assertEqual(text.count("COPY "), 1)
        for word in ("pip", "apt", "curl", "test_", "fixture", "ARG"):
            self.assertNotIn(word, text)

    def test_fixture_static(self):
        text = self.read("fixture.json")
        data = json.loads(text)
        self.assertNotIn("claims", data)
        self.assertEqual(len(data["records"]), 3)
        for item in data["records"]:
            self.assertTrue(all(v is not None for v in item.values()))
        self.assertIsNotNone(data["training_cutoff"])
        self.assertIsNotNone(data["selection_cutoff"])
        raw = text.encode("utf-8")
        report = parse_response(raw, sha(raw))
        self.assertEqual(report["status"], "consistent")

    def test_readme_lists_codes_and_report_keys(self):
        text = self.read("README.md")
        for code in split_audit.CODE_STAGE:
            self.assertIn(code, text)
        for code in RULE_CODES:
            self.assertIn(code, text)
        for key in REPORT_KEYS | CLAIM_KEYS:
            self.assertIn(key, text)

    def test_code_stage_table_is_consistent(self):
        stages = {"arguments", "source_file", "body", "decode", "json",
                  "schema", "internal", "output", "interrupt"}
        self.assertLessEqual(set(split_audit.CODE_STAGE.values()), stages)
        self.assertEqual(set(split_audit._EXIT_BY_STAGE.values()), {2})


if __name__ == "__main__":
    unittest.main()
