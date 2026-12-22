"""Reject an unrelated model before any XGBoost import or inference."""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from test_compare import make_report, P1


class ReferenceInputTest(unittest.TestCase):
    def test_wrong_model_hash_is_rejected_before_loading(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            report = make_report([P1])
            report["artifacts"] = {"train1": {"sha256_informational_only": "0" * 64}}
            (root / "baseline.json").write_text(json.dumps(report))
            (root / "model.json").write_text('{"not": "the baseline model"}')
            script = pathlib.Path(__file__).resolve().parents[1] / "reference_inference.py"
            run = subprocess.run([
                sys.executable, str(script), "--baseline", str(root / "baseline.json"),
                "--model", str(root / "model.json"), "--output", str(root / "result.json")
            ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(run.returncode, 1)
            result = json.loads((root / "result.json").read_text())
            self.assertEqual(result["status"], "fail")
            self.assertIn("model does not match", result["reasons"][0])
            self.assertEqual(result["imports"], {})


if __name__ == "__main__":
    unittest.main()
