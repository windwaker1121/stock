"""Tests for run.py (host launcher). Standard library only; docker is never executed
(subprocess.run is mocked). Install next to run.py (containers/full-rebuild/)."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("full_rebuild_launcher", os.path.join(HERE, "run.py"))
launcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launcher)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class LauncherBase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # repo layout
        self.repo = os.path.join(self.tmp, "repo")
        sdir = os.path.join(self.repo, "containers", "full-rebuild")
        os.makedirs(sdir)
        with open(os.path.join(HERE, "run.py"), "rb") as src, open(os.path.join(sdir, "run.py"), "wb") as dst:
            dst.write(src.read())
        self.script = os.path.join(sdir, "run.py")
        self.tool_hashes = {}
        for name in launcher.TOOL_NAMES:
            d = os.path.join(self.repo, "tools", launcher.TOOL_DIRS[name])
            os.makedirs(d, exist_ok=True)
            data = f"# tool {name}\n".encode()
            with open(os.path.join(d, name), "wb") as fh:
                fh.write(data)
            self.tool_hashes[name] = sha(data)
        # bundle
        self.bundle = os.path.join(self.tmp, "bundle")
        os.mkdir(self.bundle)
        self.blobs = {r: f"input {r}\n".encode() for r in launcher.ROLES}
        for r, data in self.blobs.items():
            with open(os.path.join(self.bundle, launcher.BASENAMES[r]), "wb") as fh:
                fh.write(data)
        self.msha = self.write_manifest()
        self.outputs = os.path.join(self.tmp, "outputs")
        os.mkdir(self.outputs)
        for p in (mock.patch.object(launcher.os, "getuid", return_value=1000),
                  mock.patch.object(launcher.os, "getgid", return_value=1000)):
            p.start()
            self.addCleanup(p.stop)
        self.docker = mock.patch.object(launcher.subprocess, "run",
                                        side_effect=AssertionError("docker must not be called"))
        self.docker_mock = self.docker.start()
        self.addCleanup(self.docker.stop)

    def write_manifest(self, obj=None):
        obj = obj or {"schema": launcher.MANIFEST_SCHEMA,
                      "files": {r: {"path": launcher.BASENAMES[r], "sha256": sha(self.blobs[r])}
                                for r in launcher.ROLES},
                      "tools": dict(self.tool_hashes)}
        data = json.dumps(obj, indent=1).encode()
        with open(os.path.join(self.bundle, "manifest.json"), "wb") as fh:
            fh.write(data)
        return sha(data)

    def main(self, bundle=None, output=None, msha=None, dry=True, script=None):
        argv = ["--bundle", bundle or self.bundle, "--expected-manifest-sha256", msha or self.msha,
                "--output", output or os.path.join(self.outputs, "new")]
        if dry:
            argv.append("--dry-run")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = launcher.main(argv, script_path=script or self.script)
        return rc, out.getvalue(), err.getvalue()

    def assert_refused(self, **kw):
        rc, out, err = self.main(**kw)
        self.assertEqual(rc, 2, err)
        self.assertIn("FAILED", err)
        self.assertEqual(out, "")
        self.docker_mock.assert_not_called()
        return err


class LauncherTests(LauncherBase):
    def test_dry_run_argv_readonly_files_and_single_rw_output(self):
        rc, out, err = self.main()
        self.assertEqual(rc, 0, err)
        self.docker_mock.assert_not_called()
        self.assertFalse(os.path.lexists(os.path.join(self.outputs, "new")))
        doc = json.loads(out)
        self.assertTrue(doc["dry_run"])
        self.assertEqual(doc["tool_sha256"], self.tool_hashes)
        argv = doc["argv"]
        self.assertEqual(argv[:2], ["docker", "run"])
        pairs = list(zip(argv, argv[1:]))
        for flag in (("--pull", "never"), ("--network", "none"), ("--cap-drop", "ALL"),
                     ("--security-opt", "no-new-privileges"), ("--user", "1000:1000"), ("--memory", "8g"),
                     ("--cpus", "2"), ("--pids-limit", "64"), ("--platform", "linux/amd64"), ("--tmpfs", "/tmp:rw,nosuid,nodev,size=256m"),
                     ("--entrypoint", "python")):
            self.assertIn(flag, pairs)
        self.assertIn("--rm", argv)
        self.assertIn("--read-only", argv)
        envs = {argv[i + 1] for i, a in enumerate(argv) if a == "--env"}
        self.assertEqual(envs, {"OMP_NUM_THREADS=1", "MKL_NUM_THREADS=1", "OPENBLAS_NUM_THREADS=1",
                                "PYTHONDONTWRITEBYTECODE=1"})
        mounts = [dict(kv.split("=", 1) for kv in argv[i + 1].split(",") if "=" in kv) | {
            "readonly": argv[i + 1].endswith(",readonly")} for i, a in enumerate(argv) if a == "--mount"]
        ro = [m for m in mounts if m["readonly"]]
        rw = [m for m in mounts if not m["readonly"]]
        self.assertEqual(len(rw), 1)
        self.assertEqual((rw[0]["source"], rw[0]["target"]), (self.outputs, "/outputs"))
        want = {"/inputs/manifest.json"} | {f"/inputs/{b}" for b in launcher.BASENAMES.values()}
        want |= {"/app/tools/full_rebuild/pipeline.py", "/app/tools/full_features/full_features.py",
                 "/app/tools/monthly_offline/monthly.py", "/app/tools/preprocessing_variants/variants.py",
                 "/app/tools/model_replay/replay.py"}
        self.assertEqual({m["target"] for m in ro}, want)
        self.assertEqual(len(ro), len(want))
        for m in ro:  # every read-only mount is an individual regular file, never a directory
            self.assertTrue(os.path.isfile(m["source"]) and not os.path.islink(m["source"]), m)
        self.assertNotIn("-v", argv)
        self.assertFalse(any("docker.sock" in a or ".env" in a for a in argv))
        i = argv.index(launcher.IMAGE)
        self.assertEqual(argv[i:], [launcher.IMAGE, "/app/tools/full_rebuild/pipeline.py",
                                    "--manifest", "/inputs/manifest.json",
                                    "--expected-manifest-sha256", self.msha, "--output", "/outputs/new"])

    def test_hash_and_schema_failures(self):
        self.assertIn("manifest sha256 mismatch", self.assert_refused(msha="0" * 64))
        self.assert_refused(msha="A" * 64)
        with open(os.path.join(self.bundle, "model.json"), "ab") as fh:
            fh.write(b"x")
        self.assertIn("model.json: sha256 mismatch", self.assert_refused())
        with open(os.path.join(self.bundle, "model.json"), "wb") as fh:
            fh.write(self.blobs["model"])
        with open(os.path.join(self.repo, "tools", "monthly_offline", "monthly.py"), "ab") as fh:
            fh.write(b"# tampered\n")
        self.assertIn("tool monthly.py: sha256 mismatch", self.assert_refused())
        bad = {"schema": "monthly-offline-input/1", "files": {}, "tools": {}}
        self.assert_refused(msha=self.write_manifest(bad))
        dup = b'{"schema": "full-rebuild-input/1", "schema": "full-rebuild-input/1"}'
        with open(os.path.join(self.bundle, "manifest.json"), "wb") as fh:
            fh.write(dup)
        self.assertIn("invalid strict JSON", self.assert_refused(msha=sha(dup)))

    def test_path_and_output_rejections(self):
        link = os.path.join(self.tmp, "bundle_link")
        os.symlink(self.bundle, link)
        self.assert_refused(bundle=link)
        comma = os.path.join(self.tmp, "bun,dle")
        shutil.copytree(self.bundle, comma)
        self.assert_refused(bundle=comma)
        self.assert_refused(output=os.path.join(self.bundle, "new"))               # inside bundle
        self.assert_refused(output=os.path.join(self.repo, "tools", "new"))         # inside tools tree
        self.assert_refused(output=os.path.join(self.repo, "new"))                  # parent contains tools
        self.assert_refused(output=os.path.join(self.tmp, "new"))                   # parent contains bundle
        self.assert_refused(output=os.path.join(self.outputs, "bad name"))
        self.assert_refused(output=os.path.join(self.outputs, "missing", "new"))
        os.mkdir(os.path.join(self.outputs, "exists"))
        self.assert_refused(output=os.path.join(self.outputs, "exists"))
        os.symlink(self.tmp, os.path.join(self.outputs, "dangling"))
        self.assert_refused(output=os.path.join(self.outputs, "dangling"))
        out_link = os.path.join(self.tmp, "outputs_link")
        os.symlink(self.outputs, out_link)
        self.assert_refused(output=os.path.join(out_link, "new"))
        self.assert_refused(script=os.path.join(self.tmp, "run.py"))                # not in fixed layout
        p = os.path.join(self.bundle, "prices.csv")
        os.rename(p, p + ".real")
        os.symlink(p + ".real", p)
        self.assertIn("prices.csv: cannot open", self.assert_refused())
        os.unlink(p)
        os.rename(p + ".real", p)
        with mock.patch.object(launcher.os, "getuid", return_value=0):
            self.assertIn("uid/gid 0", self.assert_refused())

    def test_runs_docker_list_args_and_propagates_exit(self):
        self.docker.stop()
        with mock.patch.object(launcher.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 3)) as run:
            rc, out, err = self.main(dry=False)
        self.docker.start()
        self.assertEqual(rc, 3)
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertIsInstance(args[0], list)
        self.assertEqual(args[0][:2], ["docker", "run"])
        self.assertNotIn("shell", kwargs)
        self.assertFalse(os.path.lexists(os.path.join(self.outputs, "new")))  # launcher never creates it
        self.docker.stop()
        with mock.patch.object(launcher.subprocess, "run", side_effect=FileNotFoundError(2, "no docker")):
            rc, out, err = self.main(dry=False)
        self.docker.start()
        self.assertEqual(rc, 2)

    def test_static_image_and_stdlib_only(self):
        self.assertRegex(launcher.IMAGE, r"\Asha256:[0-9a-f]{64}\Z")
        self.assertEqual(launcher.IMAGE,
                         "sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b")
        with open(os.path.join(HERE, "run.py"), encoding="utf-8") as fh:
            src = fh.read()
        imports = set(re.findall(r"^(?:import|from)\s+([A-Za-z_][\w.]*)", src, flags=re.M))
        self.assertTrue(imports <= {"argparse", "hashlib", "json", "math", "os", "re", "stat",
                                    "subprocess", "sys"}, imports)
        for bad in ({"schema": launcher.MANIFEST_SCHEMA, "files": {}}, []):
            with self.assertRaises(launcher.LaunchError):
                launcher.validate_manifest(bad)


if __name__ == "__main__":
    unittest.main()
