"""Codex review regressions: contradictory evidence and silent input truncation."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import validator as v
from test_validator import DROP, rec


class ReviewRegressions(unittest.TestCase):
    def test_observation_before_publication_day_rejected(self):
        record = rec(published_at=DROP, published_date="2024-02-12",
                     publication_timezone="Asia/Taipei")
        for mode in v.MODES:
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                v.derive_availability(record, mode)
        # Same-day observation is valid even though the conservative upper bound is later.
        record["published_date"] = "2024-02-10"
        self.assertEqual(v.derive_availability(record, "system")["available_at"],
                         "2024-02-10T16:00:00Z")

    def test_submicrosecond_evidence_never_silently_truncated(self):
        record = rec(published_at="2024-02-10T01:00:00.0000009Z")
        # Actual release + delay is 1.3 us, later than the 1 us cutoff. Python's
        # default parsing/rounding used to reduce both operands and select it.
        with self.assertRaises(ValueError):
            v.snapshot([record], "2024-02-10T01:00:00.000001Z", "market", 0.0000004)
        with self.assertRaises(ValueError):
            v.derive_availability(record, "market")
        with self.assertRaises(ValueError):
            v.snapshot([rec()], "2024-02-10T01:00:00.0000019Z", "market")

    def test_delay_precision_is_explicit(self):
        for delay in (0.0000004, 0.0000015, 1e300):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                v.derive_availability(rec(), "market", delay)
        out = v.derive_availability(rec(), "market", 0.000001)
        self.assertEqual(out["available_at"], "2024-02-10T01:00:00.000001Z")

    def test_cli_rejects_duplicate_keys_and_nonfinite_metadata(self):
        payload = {"records": [rec()], "mode": "market",
                   "decisions": ["2024-02-12T00:00:00Z"]}
        duplicate = json.dumps(payload).replace('"revision_seq": 1',
                                                '"revision_seq": 99, "revision_seq": 1')
        overflow = json.dumps(payload).replace('"value": 100',
                                               '"metadata": 1e999, "value": 100')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.json"
            for raw in (duplicate, overflow):
                path.write_text(raw, encoding="utf-8")
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    status = v.main([str(path)])
                self.assertEqual(status, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(json.loads(err.getvalue())["error"]["type"], "invalid_input")

    def test_day_bound_uses_local_calendar_across_dst(self):
        record = rec(published_at=DROP, first_seen_at=DROP,
                     published_date="2024-03-10", publication_timezone="America/New_York")
        self.assertEqual(v.derive_availability(record, "market")["available_at"],
                         "2024-03-11T04:00:00Z")


if __name__ == "__main__":
    unittest.main()
