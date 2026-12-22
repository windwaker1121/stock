"""Synthetic tests for check_input.py (stdlib unittest; no real data)."""
import copy
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_input as ci  # noqa: E402

SCRIPT = os.path.join(HERE, "check_input.py")
FEATURES = ["feat_alpha", "feat_beta"]
GATES = ["gate_only", "feat_alpha", "feat_beta"]  # 3 gate columns vs 2 model features
ROWS = [["2024-01-31", "1101"], ["2024-01-31", "2330"], ["2024-02-29", "1101"]]
VALUES = [1.0, 2.0, 3.5, -0.0, 1e-300, 4.25]
ARTIFACT_BYTES = {
    "code": b"synthetic code text v1\n",
    "model": b"synthetic model placeholder bytes, not a pickle\n",
    "raw_cache": b"synthetic raw cache bytes\n",
    "universe": b"synthetic universe list\n",
}
NAN = float("nan")
INF = float("inf")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def f8(values):
    return struct.pack("<%dd" % len(values), *values)


def build(values=VALUES, rows=ROWS, nan_policy="allow"):
    contract = {
        "schema_version": 1,
        "description": "synthetic test contract",
        "baseline_mode": "legacy_compatibility",
        "feature_names": list(FEATURES),
        "gate_features": list(GATES),
        "matrix_dtype": "<f8",
        "preprocessing_id": "synthetic-prep-v1",
        "nan_policy": nan_policy,
        "artifacts": {k: sha(v) for k, v in ARTIFACT_BYTES.items()},
    }
    matrix = f8(values)
    package = {"schema_version": 1}
    package.update({k: copy.deepcopy(contract[k]) for k in ci.SHARED_FIELDS})
    package.update({"row_keys": copy.deepcopy(rows), "shape": [len(rows), len(FEATURES)],
                    "matrix_sha256": sha(matrix)})
    return contract, package, matrix, dict(contract["artifacts"])


class Base(unittest.TestCase):
    def check_flags(self, report):
        self.assertIs(report["model_executed"], False)
        self.assertIs(report["preprocessing_recomputed"], False)
        self.assertIs(report["point_in_time_verified"], False)

    def assert_pass(self, report):
        self.assertEqual(report["status"], "pass", report["errors"])
        self.assertEqual(report["errors"], [])
        self.check_flags(report)

    def assert_fail(self, report, *needles):
        self.assertEqual(report["status"], "fail")
        self.assertTrue(report["errors"])
        joined = "\n".join(report["errors"])
        for needle in needles:
            self.assertIn(needle, joined)
        self.check_flags(report)


class ValidateTests(Base):
    def test_valid_two_features_with_three_gate_columns(self):
        c, p, m, h = build()
        r = ci.validate(c, p, m, h)
        self.assert_pass(r)
        self.assertEqual((r["row_count"], r["feature_count"]), (3, 2))
        self.assertEqual(r["nan_count"], 0)
        self.assertEqual(r["matrix_sha256"], sha(m))
        self.assertRegex(r["contract_sha256"], r"^[0-9a-f]{64}$")
        json.dumps(r, allow_nan=False)

    def test_two_stocks_same_date_and_unicode_ids_valid(self):
        rows = [["2024-03-29", "A股-01"], ["2024-03-29", "B股-02"]]
        self.assert_pass(ci.validate(*build(values=[1.0, 2.0, 3.0, 4.0], rows=rows)))

    def test_reordered_features_rejected_even_with_matching_length(self):
        c, p, m, h = build()
        p["feature_names"] = list(reversed(FEATURES))
        self.assert_fail(ci.validate(c, p, m, h), "package.feature_names", "different order")

    def test_gate_features_missing_changed_or_reordered_rejected(self):
        for gates in (["feat_alpha", "feat_beta"], ["gate_other", "feat_alpha", "feat_beta"],
                      ["feat_alpha", "gate_only", "feat_beta"]):
            c, p, m, h = build()
            p["gate_features"] = gates
            self.assert_fail(ci.validate(c, p, m, h), "package.gate_features")

    def test_contract_duplicate_features_or_feature_outside_gate_rejected(self):
        c, p, m, h = build()
        c["feature_names"] = ["feat_alpha", "feat_alpha"]
        self.assert_fail(ci.validate(c, p, m, h), "duplicate name")
        c, p, m, h = build()
        c["gate_features"] = ["gate_only", "feat_alpha", "gate_only"]
        self.assert_fail(ci.validate(c, p, m, h), "duplicate name")
        c, p, m, h = build()
        c["feature_names"] = ["feat_alpha", "feat_unknown"]
        self.assert_fail(ci.validate(c, p, m, h), "not in gate_features")

    def test_unsupported_pit_mode_rejected(self):
        for mode in ("strict_pit", "point_in_time", "", None):
            c, p, m, h = build()
            c["baseline_mode"] = mode
            p["baseline_mode"] = mode
            self.assert_fail(ci.validate(c, p, m, h), "contract.baseline_mode")

    def test_schema_version_and_unknown_fields_rejected(self):
        for bad in (True, "1", 1.0, 2):
            c, p, m, h = build()
            c["schema_version"] = bad
            self.assert_fail(ci.validate(c, p, m, h), "contract.schema_version")
        c, p, m, h = build()
        p["schema_version"] = True
        self.assert_fail(ci.validate(c, p, m, h), "package.schema_version")
        c, p, m, h = build()
        c["strict_pit"] = True
        self.assert_fail(ci.validate(c, p, m, h), "unknown field")
        c, p, m, h = build()
        p["filled_nan"] = 0
        self.assert_fail(ci.validate(c, p, m, h), "unknown field")
        c, p, m, h = build()
        del p["row_keys"]
        self.assert_fail(ci.validate(c, p, m, h), "missing required field")

    def test_same_shape_different_artifact_rejected(self):
        c, p, m, h = build()
        h["model"] = sha(b"synthetic model placeholder bytes, not a pickle!\n")
        self.assert_fail(ci.validate(c, p, m, h), "hash mismatch", "model")

    def test_missing_and_extra_artifact_names_rejected(self):
        c, p, m, h = build()
        del h["universe"]
        self.assert_fail(ci.validate(c, p, m, h), "missing artifact", "universe")
        c, p, m, h = build()
        h["extra_notes"] = sha(b"x")
        self.assert_fail(ci.validate(c, p, m, h), "unexpected artifact", "extra_notes")
        c, p, m, h = build()
        h["code"] = h["code"].upper()
        self.assert_fail(ci.validate(c, p, m, h), "lowercase 64-hex")
        c, p, m, h = build()
        p["artifacts"] = dict(p["artifacts"], code=sha(b"other"))
        self.assert_fail(ci.validate(c, p, m, h), "package.artifacts")

    def test_changed_matrix_bit_rejected(self):
        c, p, m, h = build()
        flipped = bytearray(m)
        flipped[3] ^= 0x01
        r = ci.validate(c, p, bytes(flipped), h)
        self.assert_fail(r, "does not match SHA-256")
        self.assertEqual(r["matrix_sha256"], sha(bytes(flipped)))

    def test_float32_dtype_and_float32_bytes_rejected(self):
        c, p, m, h = build()
        c["matrix_dtype"] = p["matrix_dtype"] = "<f4"
        self.assert_fail(ci.validate(c, p, m, h), "contract.matrix_dtype")
        c, p, m, h = build()
        p["matrix_dtype"] = ">f8"
        self.assert_fail(ci.validate(c, p, m, h), "package.matrix_dtype")
        c, p, _, h = build()
        m32 = struct.pack("<6f", *VALUES)
        p["matrix_sha256"] = sha(m32)
        self.assert_fail(ci.validate(c, p, m32, h), "truncated")

    def test_truncated_and_trailing_bytes_rejected(self):
        for data, needle in ((f8(VALUES)[:-1], "truncated"), (f8(VALUES) + b"\x00", "trailing bytes"),
                             (f8(VALUES) + f8([0.0]), "trailing bytes"), (b"", "truncated")):
            c, p, _, h = build()
            p["matrix_sha256"] = sha(data)
            r = ci.validate(c, p, data, h)
            self.assert_fail(r, needle)
            self.assertIsNone(r["nan_count"])

    def test_nan_counted_when_allowed_and_rejected_by_policy(self):
        values = [1.0, NAN, 3.0, 4.0, NAN, 6.0]
        c, p, m, h = build(values=values, nan_policy="allow")
        r = ci.validate(c, p, m, h)
        self.assert_pass(r)
        self.assertEqual(r["nan_count"], 2)
        self.assertEqual(r["matrix_sha256"], sha(m))  # bytes untouched, not filled
        c, p, m, h = build(values=values, nan_policy="reject")
        r = ci.validate(c, p, m, h)
        self.assert_fail(r, "NaN", "reject")
        self.assertEqual(r["nan_count"], 2)

    def test_inf_rejected_regardless_of_nan_policy(self):
        for policy in ("allow", "reject"):
            for bad in (INF, -INF):
                c, p, m, h = build(values=[1.0, 2.0, 3.0, bad, 5.0, 6.0], nan_policy=policy)
                r = ci.validate(c, p, m, h)
                self.assert_fail(r, "Inf", "row 1, column 1")
                self.assertEqual(r["inf_count"], 1)

    def test_bad_shape_rejected(self):
        one = [["2024-01-31", "1101"]]
        c, p, m, h = build(values=[1.0, 2.0], rows=one)
        self.assert_pass(ci.validate(c, p, m, h))
        for shape in ([True, 2], [1, 2.0], [0, 2], [1], "1x2", [-1, 2]):
            c, p, m, h = build(values=[1.0, 2.0], rows=one)
            p["shape"] = shape
            self.assert_fail(ci.validate(c, p, m, h), "package.shape")
        c, p, m, h = build()
        p["shape"] = [4, 2]
        self.assert_fail(ci.validate(c, p, m, h), "len(row_keys)")
        c, p, m, h = build()
        p["shape"] = [2, 3]
        self.assert_fail(ci.validate(c, p, m, h), "len(feature_names)")

    def test_duplicate_unsorted_and_invalid_row_keys_rejected(self):
        cases = (
            ([["2024-01-31", "1101"], ["2024-01-31", "1101"], ["2024-02-29", "1101"]], "duplicate key"),
            ([["2024-02-29", "1101"], ["2024-01-31", "1101"], ["2024-01-31", "2330"]], "out of order"),
            ([["2024-01-31", "2330"], ["2024-01-31", "1101"], ["2024-02-29", "1101"]], "out of order"),
            ([["2024-01-31", "1101"], ["2024-02-30", "1101"], ["2024-03-29", "1101"]], "not a real calendar date"),
            ([["2024-1-31", "1101"], ["2024-02-29", "1101"], ["2024-03-29", "1101"]], "YYYY-MM-DD"),
            ([["20240131", "1101"], ["2024-02-29", "1101"], ["2024-03-29", "1101"]], "YYYY-MM-DD"),
            ([["2024-01-31", ""], ["2024-02-29", "1101"], ["2024-03-29", "1101"]], "stock_id"),
            ([["2024-01-31", 1101], ["2024-02-29", "1101"], ["2024-03-29", "1101"]], "stock_id"),
            ([["2024-01-31"], ["2024-02-29", "1101"], ["2024-03-29", "1101"]], "length 2"),
        )
        for rows, needle in cases:
            c, p, m, h = build(rows=rows)
            self.assert_fail(ci.validate(c, p, m, h), needle)
        c, p, m, h = build()
        p["row_keys"] = []
        self.assert_fail(ci.validate(c, p, m, h), "package.row_keys")

    def test_preprocessing_or_nan_policy_change_rejected(self):
        c, p, m, h = build()
        p["preprocessing_id"] = "synthetic-prep-v2"
        self.assert_fail(ci.validate(c, p, m, h), "package.preprocessing_id")
        c, p, m, h = build()
        p["nan_policy"] = "reject"
        self.assert_fail(ci.validate(c, p, m, h), "package.nan_policy")
        c, p, m, h = build()
        c["preprocessing_id"] = ""
        self.assert_fail(ci.validate(c, p, m, h), "contract.preprocessing_id")

    def test_malformed_inputs_fail_cleanly(self):
        c, p, m, h = build()
        for args in ((None, p, m, h), (c, [], m, h), (c, p, "not bytes", h), (c, p, m, ["code"])):
            r = ci.validate(*args)
            self.assert_fail(r)
        c, p, m, h = build()
        c["artifacts"] = {}
        self.assert_fail(ci.validate(c, p, m, h), "contract.artifacts")
        c, p, m, h = build()
        c["nan_policy"] = "fill_zero"
        self.assert_fail(ci.validate(c, p, m, h), "contract.nan_policy")

    def test_strict_json_loader(self):
        self.assertEqual(ci.load_json(b'{"a": 1.5}'), {"a": 1.5})
        for text in ('{"a": 1, "a": 2}', '{"a": NaN}', '{"a": -Infinity}', '{"a": 1e999}',
                     '{"a": [1, {"b": 1, "b": 1}]}', '{"a": '):
            with self.assertRaises(ValueError, msg=text):
                ci.load_json(text.encode("utf-8"))


class CliTests(Base):
    def write_case(self, tmp, c, p, m, artifact_bytes=ARTIFACT_BYTES):
        paths = {}
        for name, obj in (("contract", c), ("package", p)):
            paths[name] = os.path.join(tmp, name + ".json")
            with open(paths[name], "w", encoding="utf-8") as handle:
                json.dump(obj, handle)
        paths["matrix"] = os.path.join(tmp, "matrix.bin")
        with open(paths["matrix"], "wb") as handle:
            handle.write(m)
        argv = ["--contract", paths["contract"], "--package", paths["package"], "--matrix", paths["matrix"]]
        for name, data in artifact_bytes.items():
            path = os.path.join(tmp, "artifact_" + name)
            with open(path, "wb") as handle:
                handle.write(data)
            argv += ["--artifact", f"{name}={path}"]
        return argv, paths

    def run_cli(self, argv):
        proc = subprocess.run([sys.executable, "-I", SCRIPT, *argv], capture_output=True,
                              text=True, timeout=120)
        self.assertNotIn("Traceback", proc.stderr)
        return proc, json.loads(proc.stdout)

    def test_cli_valid_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, _ = self.write_case(tmp, *build()[:3])
            proc, report = self.run_cli(argv)
            self.assertEqual(proc.returncode, 0, report["errors"])
            self.assert_pass(report)
            self.assertEqual(report["row_count"], 3)

    def test_cli_changed_artifact_content_fails(self):
        changed = dict(ARTIFACT_BYTES, model=b"different synthetic model text\n")
        with tempfile.TemporaryDirectory() as tmp:
            argv, _ = self.write_case(tmp, *build()[:3], artifact_bytes=changed)
            proc, report = self.run_cli(argv)
            self.assertEqual(proc.returncode, 2)
            self.assert_fail(report, "hash mismatch")

    def test_cli_bad_json_usage_and_missing_files_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, paths = self.write_case(tmp, *build()[:3])
            for bad, needle in (('{"schema_version": 1, "schema_version": 1}', "duplicate JSON key"),
                                ('{"x": NaN}', "non-finite"), ('{"x": 1e999}', "overflows"),
                                ("{not json", "invalid JSON")):
                with open(paths["contract"], "w", encoding="utf-8") as handle:
                    handle.write(bad)
                proc, report = self.run_cli(argv)
                self.assertEqual(proc.returncode, 2)
                self.assert_fail(report, needle)
            argv, paths = self.write_case(tmp, *build()[:3])
            variants = (
                (argv[:4] + argv[6:], "usage"),  # no --matrix
                (argv + ["--artifact", "code=" + paths["matrix"]], "duplicate artifact name"),
                (argv + ["--matrix", paths["matrix"]], "exactly once"),
                (argv + ["--artifact", "noequals"], "NAME=PATH"),
                (argv[:6] + ["--artifact", "code=" + os.path.join(tmp, "missing.bin")], "cannot read"),
                (argv[:6] + ["--artifact", "code=" + tmp], "cannot read"),
                (["--bogus"], "usage"),
            )
            for args, needle in variants:
                proc, report = self.run_cli(args)
                self.assertEqual(proc.returncode, 2, args)
                self.assert_fail(report, needle)


if __name__ == "__main__":
    unittest.main()
