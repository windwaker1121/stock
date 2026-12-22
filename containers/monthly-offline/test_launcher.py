"""Host-side tests for run_container.py (standard library only; docker is never started)."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import run as rc  # noqa: E402

EXPECTED_IMAGE = "sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b"


def sha(b):
    return hashlib.sha256(b).hexdigest()


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="launcher-test-"))
        self.repo = os.path.join(self.tmp, "repo")
        self.script = os.path.join(self.repo, "containers", "monthly-offline", "run.py")
        os.makedirs(os.path.dirname(self.script))
        with open(self.script, "w") as fh:
            fh.write("# installed launcher placeholder\n")
        for _, parts, _ in rc.TOOL_LAYOUT:
            p = os.path.join(self.repo, *parts)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(f"# {parts[-1]}\n")
        self.bundle = self.make_bundle(os.path.join(self.tmp, "bundle"))
        self.outs = os.path.join(self.tmp, "outs")
        os.mkdir(self.outs)
        self.uid = mock.patch.object(rc.os, "getuid", return_value=1000)
        self.gid = mock.patch.object(rc.os, "getgid", return_value=1000)
        self.uid.start()
        self.gid.start()

    def tearDown(self):
        mock.patch.stopall()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_bundle(self, path, mutate=None):
        os.makedirs(path)
        hashes = {}
        for role, name in rc.BASENAMES.items():
            data = f"content of {name}".encode()
            with open(os.path.join(path, name), "wb") as fh:
                fh.write(data)
            hashes[role] = sha(data)
        with open(os.path.join(path, ".env"), "w") as fh:
            fh.write("SECRET=do-not-mount\n")
        manifest = {"schema": rc.MANIFEST_SCHEMA,
                    "files": {r: {"path": rc.BASENAMES[r], "sha256": hashes[r]} for r in rc.ROLES}}
        if mutate:
            mutate(manifest)
        data = json.dumps(manifest).encode()
        with open(os.path.join(path, "manifest.json"), "wb") as fh:
            fh.write(data)
        self.manifest_sha = sha(data)
        return path

    def launch(self, *extra, bundle=None, output=None, expected=None, script=None, run_rc=0):
        argv = ["--bundle", bundle or self.bundle, "--expected-manifest-sha256", expected or self.manifest_sha,
                "--output", output or os.path.join(self.outs, "run1"), *extra]
        out, err = io.StringIO(), io.StringIO()
        fake = mock.Mock(return_value=subprocess.CompletedProcess([], run_rc))
        with mock.patch.object(rc.subprocess, "run", fake), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = rc.main(argv, script_path=script or self.script)
        self.stdout, self.stderr, self.run_mock = out.getvalue(), err.getvalue(), fake
        return code

    def assertRefused(self, code):
        self.assertEqual(code, 2, self.stderr)
        self.run_mock.assert_not_called()

    @staticmethod
    def mounts(argv):
        out = []
        for i, a in enumerate(argv):
            if a == "--mount":
                out.append(dict(kv.split("=", 1) if "=" in kv else (kv, True) for kv in argv[i + 1].split(",")))
        return out

    # ------------------------------------------------------------ happy paths
    def test_dry_run_prints_command_without_docker_or_mkdir(self):
        target = os.path.join(self.outs, "run1")
        code = self.launch("--dry-run", output=target)
        self.assertEqual(code, 0, self.stderr)
        self.run_mock.assert_not_called()
        self.assertFalse(os.path.lexists(target))
        info = json.loads(self.stdout)
        self.assertTrue(info["dry_run"])
        self.assertEqual(info["image"], EXPECTED_IMAGE)
        self.assertIsInstance(info["argv"], list)

    def test_command_flags_image_and_narrow_mounts(self):
        code = self.launch(run_rc=0)
        self.assertEqual(code, 0, self.stderr)
        self.run_mock.assert_called_once()
        args, kwargs = self.run_mock.call_args
        argv = args[0]
        self.assertIsInstance(argv, list)
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(argv[:2], ["docker", "run"])
        joined = " ".join(argv)
        for pair in (["--pull", "never"], ["--platform", "linux/amd64"], ["--network", "none"],
                     ["--tmpfs", "/tmp:rw,nosuid,nodev,size=128m"], ["--cap-drop", "ALL"],
                     ["--security-opt", "no-new-privileges"], ["--user", "1000:1000"], ["--memory", "2g"],
                     ["--cpus", "1"], ["--pids-limit", "64"], ["--entrypoint", "python"]):
            i = argv.index(pair[0])
            self.assertEqual(argv[i:i + 2], pair)
        self.assertIn("--read-only", argv)
        for env in ("OMP_NUM_THREADS=1", "MKL_NUM_THREADS=1", "OPENBLAS_NUM_THREADS=1", "PYTHONDONTWRITEBYTECODE=1",
                    "MPLCONFIGDIR=/tmp/matplotlib", "PYTHONPATH=/tool:/variants:/replay"):
            self.assertIn(env, argv)
        img = argv.index(EXPECTED_IMAGE)
        self.assertEqual(argv[img + 1:], ["/tool/monthly.py", "--manifest", "/inputs/manifest.json",
                                          "--expected-manifest-sha256", self.manifest_sha, "--output", "/out/run1"])
        mounts = self.mounts(argv)
        targets = {m["target"]: m for m in mounts}
        expected_ro = {"/inputs/manifest.json", "/inputs/contract.json", "/inputs/package.json",
                       "/inputs/reference.json", "/inputs/model.json", "/inputs/source.parquet",
                       "/tool/monthly.py", "/variants/variants.py", "/replay/replay.py"}
        self.assertEqual(set(targets), expected_ro | {"/out"})
        for t in expected_ro:
            self.assertIs(targets[t].get("readonly"), True, t)
            self.assertEqual(targets[t]["type"], "bind")
        self.assertNotIn("readonly", targets["/out"])
        self.assertEqual(targets["/out"]["source"], self.outs)
        self.assertEqual(targets["/inputs/model.json"]["source"], os.path.join(self.bundle, "model.json"))
        self.assertEqual(targets["/tool/monthly.py"]["source"],
                         os.path.join(self.repo, "tools", "monthly_offline", "monthly.py"))
        for m in mounts:
            self.assertNotEqual(m["source"], self.bundle, "bundle must never be mounted recursively")
        self.assertNotIn(".env", joined)
        for bad in ("/etc", ".docker", ".ssh", "docker.sock", "--privileged", "-v"):
            self.assertNotIn(bad, argv)
        self.assertFalse(os.path.lexists(os.path.join(self.outs, "run1")), "launcher must not mkdir output")

    def test_exit_code_passthrough(self):
        for rc_value in (0, 2, 7):
            with self.subTest(rc=rc_value):
                self.assertEqual(self.launch(run_rc=rc_value), rc_value)

    def test_docker_missing(self):
        with mock.patch.object(rc.subprocess, "run", side_effect=FileNotFoundError(2, "docker")), \
                contextlib.redirect_stderr(io.StringIO()):
            code = rc.main(["--bundle", self.bundle, "--expected-manifest-sha256", self.manifest_sha,
                            "--output", os.path.join(self.outs, "x")], script_path=self.script)
        self.assertEqual(code, 2)

    # ------------------------------------------------------------ refusals
    def test_manifest_tamper(self):
        with open(os.path.join(self.bundle, "manifest.json"), "ab") as fh:
            fh.write(b" ")
        self.assertRefused(self.launch())
        self.assertIn("manifest sha256 mismatch", self.stderr)

    def test_wrong_or_malformed_expected_hash(self):
        self.assertRefused(self.launch(expected="0" * 64))
        self.assertRefused(self.launch(expected=self.manifest_sha.upper()))

    def test_input_tamper(self):
        with open(os.path.join(self.bundle, "source.parquet"), "ab") as fh:
            fh.write(b"x")
        self.assertRefused(self.launch("--dry-run"))
        self.assertIn("source.parquet", self.stderr)

    def test_manifest_schema_strict(self):
        cases = {"traversal": lambda m: m["files"]["model"].update(path="../model.json"),
                 "extra_top": lambda m: m.update(note="x"),
                 "extra_role": lambda m: m["files"].update(env={"path": ".env", "sha256": "0" * 64}),
                 "extra_field": lambda m: m["files"]["source"].update(size=3),
                 "schema": lambda m: m.update(schema="monthly-offline-input/0")}
        for label, mut in cases.items():
            with self.subTest(case=label):
                b = self.make_bundle(os.path.join(self.tmp, f"b-{label}"), mutate=mut)
                self.assertRefused(self.launch("--dry-run", bundle=b))

    def test_duplicate_json_key(self):
        p = os.path.join(self.bundle, "manifest.json")
        text = Path(p).read_text().replace('{"schema"', '{"schema": "x", "schema"', 1).encode()
        with open(p, "wb") as fh:
            fh.write(text)
        self.assertRefused(self.launch("--dry-run", expected=sha(text)))

    def test_existing_and_broken_symlink_output(self):
        existing = os.path.join(self.outs, "exists")
        os.mkdir(existing)
        self.assertRefused(self.launch("--dry-run", output=existing))
        dangling = os.path.join(self.outs, "dangling")
        os.symlink(os.path.join(self.tmp, "nowhere"), dangling)
        self.assertRefused(self.launch("--dry-run", output=dangling))

    def test_symlinked_paths_rejected(self):
        link_parent = os.path.join(self.tmp, "outs-link")
        os.symlink(self.outs, link_parent)
        self.assertRefused(self.launch("--dry-run", output=os.path.join(link_parent, "r")))
        link_bundle = os.path.join(self.tmp, "bundle-link")
        os.symlink(self.bundle, link_bundle)
        self.assertRefused(self.launch("--dry-run", bundle=link_bundle))
        model = os.path.join(self.bundle, "model.json")
        real = os.path.join(self.tmp, "model-real.json")
        os.rename(model, real)
        os.symlink(real, model)
        self.assertRefused(self.launch("--dry-run"))

    def test_commas_refused(self):
        comma_out = os.path.join(self.tmp, "out,parent")
        os.mkdir(comma_out)
        self.assertRefused(self.launch("--dry-run", output=os.path.join(comma_out, "r")))
        comma_bundle = os.path.join(self.tmp, "bun,dle")
        shutil.copytree(self.bundle, comma_bundle)
        self.assertRefused(self.launch("--dry-run", bundle=comma_bundle))
        self.assertRefused(self.launch("--dry-run", output=os.path.join(self.outs, "a,b")))

    def test_overlapping_output_refused(self):
        self.assertRefused(self.launch("--dry-run", output=os.path.join(self.bundle, "run")))
        sub = os.path.join(self.bundle, "sub")
        os.mkdir(sub)
        self.assertRefused(self.launch("--dry-run", output=os.path.join(sub, "run")))
        self.assertRefused(self.launch("--dry-run", output=os.path.join(self.tmp, "run")))  # contains bundle/repo
        self.assertRefused(self.launch("--dry-run", output=os.path.join(self.repo, "run")))
        tooldir = os.path.join(self.repo, "tools", "monthly_offline")
        self.assertRefused(self.launch("--dry-run", output=os.path.join(tooldir, "run")))

    def test_output_parent_must_exist(self):
        self.assertRefused(self.launch("--dry-run", output=os.path.join(self.outs, "missing", "r")))

    def test_root_user_refused(self):
        with mock.patch.object(rc.os, "getuid", return_value=0):
            self.assertRefused(self.launch("--dry-run"))
        with mock.patch.object(rc.os, "getgid", return_value=0):
            self.assertRefused(self.launch("--dry-run"))

    def test_layout_required(self):
        wrong = os.path.join(self.tmp, "run_container.py")
        with open(wrong, "w") as fh:
            fh.write("#\n")
        self.assertRefused(self.launch("--dry-run", script=wrong))
        os.unlink(os.path.join(self.repo, "tools", "model_replay", "replay.py"))
        self.assertRefused(self.launch("--dry-run"))

    def test_stdlib_only(self):
        with open(rc.__file__) as fh:
            src = fh.read()
        for needle in ("import numpy", "import pandas", "import variants", "import replay", "import monthly",
                       "import xgboost", "shell=True", "os.system", "Popen"):
            self.assertNotIn(needle, src)


if __name__ == "__main__":
    unittest.main()
