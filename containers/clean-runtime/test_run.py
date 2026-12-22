"""stdlib-only unit tests for the clean-runtime profile launcher (run.py).

No Docker, numpy or real data are needed: bundles are synthetic and legacy.prepare is
mocked where noted. Classes RealLegacy* load the provided sealed launcher copy
(previous_launcher.py, or ../full-rebuild/run.py when installed in the repo) and spy on
its verify_bundle / resolve_layout.

NOTE: the temporary repo layout uses the bytes of the provided copy and patches
run.LEGACY_SHA256 to their actual sha256 so that the logic is exercised even if the
copy differs; TestHardcodedConstants separately asserts that the copy matches the
hardcoded hash (if it does, the patch is a no-op).
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_PATH = os.path.join(HERE, "run.py")
EXPECTED_LEGACY_SHA = "2b6436cec130b5b838308f3cf7c0470c3eb58ab199663e6c4188b7c533a6a66b"
EXPECTED_BASE = ("python:3.11.16-slim-trixie@sha256:"
                 "e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e")


def _load_run():
    spec = importlib.util.spec_from_file_location("clean_runtime_run_under_test", RUN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run = _load_run()


def _find_legacy():
    for cand in (os.path.join(HERE, "previous_launcher.py"),
                 os.path.join(HERE, "..", "full-rebuild", "run.py")):
        if os.path.isfile(cand):
            return os.path.normpath(cand)
    return None


LEGACY_SRC = _find_legacy()
LEGACY_BYTES = None
if LEGACY_SRC is not None:
    with open(LEGACY_SRC, "rb") as _fh:
        LEGACY_BYTES = _fh.read()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data):
    with open(path, "wb") as fh:
        fh.write(data)


class TestHardcodedConstants(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(run.LEGACY_SHA256, EXPECTED_LEGACY_SHA)
        self.assertEqual(run.BASE_IMAGE, EXPECTED_BASE)
        self.assertEqual(run.LEGACY_RELPATH, ("..", "..", "containers", "full-rebuild", "run.py"))
        self.assertEqual(run.PLATFORM, "linux/amd64")
        self.assertEqual(run.PROFILE_MAX_BYTES, 65536)

    def test_provided_copy_matches_hardcoded_hash(self):
        if LEGACY_BYTES is None:
            self.skipTest("sealed launcher copy not found")
        self.assertEqual(sha(LEGACY_BYTES), EXPECTED_LEGACY_SHA,
                         "provided sealed launcher copy does not match the hardcoded hash")


class TestCli(unittest.TestCase):
    BASE = ["--profile", "/p/profile.json", "--expected-profile-sha256", "a" * 64,
            "--bundle", "/b", "--expected-manifest-sha256", "b" * 64, "--output", "/o/new"]

    def _exit_code(self, argv):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            run.parse_args(argv)
        return cm.exception.code

    def test_base_accepted(self):
        a = run.parse_args(self.BASE + ["--dry-run"])
        self.assertTrue(a.dry_run)
        self.assertEqual(a.profile, "/p/profile.json")

    def test_rejects_image_and_module_args(self):
        for extra in (["--image", "sha256:" + "c" * 64], ["--module", "/x.py"], ["--legacy", "/x.py"],
                      ["--launcher", "/x.py"], ["--module-path", "/x"], ["--base", "x"]):
            self.assertEqual(self._exit_code(self.BASE + extra), 2, extra)

    def test_rejects_abbreviations_and_missing(self):
        argv = list(self.BASE)
        argv[0] = "--prof"
        self.assertEqual(self._exit_code(argv), 2)
        self.assertEqual(self._exit_code(self.BASE[:-2]), 2)


class TestProfileSchema(unittest.TestCase):
    M = "a" * 64

    def good(self, **over):
        d = {"schema": "clean-runtime-profile/1", "image": "sha256:" + "b" * 64,
             "platform": "linux/amd64", "base_image": EXPECTED_BASE,
             "requirements_sha256": "c" * 64, "wheel_manifest_sha256": "d" * 64,
             "input_manifest_sha256": self.M, "launcher_sha256": run.LEGACY_SHA256}
        d.update(over)
        return d

    def bad(self, obj):
        with self.assertRaises(run.LaunchError):
            run.validate_profile(obj, self.M)

    def test_valid(self):
        self.assertEqual(run.validate_profile(self.good(), self.M), self.good())

    def test_exact_keys(self):
        d = self.good()
        del d["platform"]
        self.bad(d)
        self.bad(self.good(extra="x"))
        self.bad([self.good()])
        self.bad("x")

    def test_types(self):
        for k in run.PROFILE_KEYS:
            for v in (1, None, True, ["x"], {"a": "b"}, 1.5):
                self.bad(self.good(**{k: v}))

    def test_schema_platform_base(self):
        self.bad(self.good(schema="clean-runtime-profile/2"))
        for plat in ("linux/arm64", "linux/amd64 ", "Linux/amd64", "linux/amd64/v2"):
            self.bad(self.good(platform=plat))
        for base in ("python:3.11.16-slim-trixie", EXPECTED_BASE[:-1] + "0",
                     "docker.io/library/" + EXPECTED_BASE, EXPECTED_BASE + " "):
            self.bad(self.good(base_image=base))

    def test_image(self):
        for img in ("b" * 64, "sha256:" + "B" * 64, "sha256:" + "b" * 63, "repo:tag",
                    "sha256:" + "b" * 64 + "\n", run.LEGACY_IMAGE):
            self.bad(self.good(image=img))

    def test_hashes(self):
        for k in run.PROFILE_HASH_KEYS:
            for v in ("C" * 64, "c" * 63, "sha256:" + "c" * 64, "g" * 64, ""):
                self.bad(self.good(**{k: v}))

    def test_launcher_and_manifest_binding(self):
        self.bad(self.good(launcher_sha256="e" * 64))
        self.bad(self.good(input_manifest_sha256="e" * 64))

    def test_strict_json(self):
        ok = json.dumps(self.good()).encode()
        self.assertEqual(run._loads_strict(ok), self.good())
        for doc in (b'{"a": "1", "a": "2"}', b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}',
                    b'{"a": 1e999}', b'{"a": -1e999}', b'{"a": ' + b"9" * 200 + b"}",
                    b"\xff\xfe", b"{not json", b'{"a": "1"} trailing'):
            with self.assertRaises(run.LaunchError, msg=doc[:30]):
                run._loads_strict(doc)

    def test_json_error_does_not_echo_content(self):
        with self.assertRaises(run.LaunchError) as cm:
            run._loads_strict(b'{"secret-key-xyz": "1", "secret-key-xyz": "2"}')
        self.assertNotIn("secret-key-xyz", str(cm.exception))


class Base(unittest.TestCase):
    """Temporary repo layout: <tmp>/repo/containers/{clean-runtime,full-rebuild}/run.py."""

    def setUp(self):
        if LEGACY_BYTES is None:
            self.skipTest("sealed launcher copy not found")
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cleanrt"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        self.cr_dir = os.path.join(self.repo, "containers", "clean-runtime")
        self.fr_dir = os.path.join(self.repo, "containers", "full-rebuild")
        os.makedirs(self.cr_dir)
        os.makedirs(self.fr_dir)
        self.script = os.path.join(self.cr_dir, "run.py")
        write(self.script, b"# placeholder for the installed clean-runtime launcher\n")
        self.legacy_path = os.path.join(self.fr_dir, "run.py")
        write(self.legacy_path, LEGACY_BYTES)
        self.legacy_sha = sha(LEGACY_BYTES)
        p = mock.patch.object(run, "LEGACY_SHA256", self.legacy_sha)
        p.start()
        self.addCleanup(p.stop)
        self.cfg = os.path.join(self.tmp, "cfg")
        self.out_parent = os.path.join(self.tmp, "out")
        self.bundle = os.path.join(self.tmp, "bundle")
        for d in (self.cfg, self.out_parent, self.bundle):
            os.makedirs(d)
        self.output = os.path.join(self.out_parent, "result1")
        self.manifest_sha = "a" * 64
        self.image = "sha256:" + "b" * 64

    def profile_obj(self, **over):
        d = {"schema": "clean-runtime-profile/1", "image": self.image, "platform": "linux/amd64",
             "base_image": EXPECTED_BASE, "requirements_sha256": "c" * 64,
             "wheel_manifest_sha256": "d" * 64, "input_manifest_sha256": self.manifest_sha,
             "launcher_sha256": self.legacy_sha}
        d.update(over)
        return d

    def write_profile(self, data=None, directory=None, name="profile.json"):
        if data is None:
            data = json.dumps(self.profile_obj(), sort_keys=True).encode()
        path = os.path.join(directory or self.cfg, name)
        write(path, data)
        return path, sha(data)

    def argv(self, profile, psha, dry=False):
        a = ["--profile", profile, "--expected-profile-sha256", psha, "--bundle", self.bundle,
             "--expected-manifest-sha256", self.manifest_sha, "--output", self.output]
        return a + (["--dry-run"] if dry else [])

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = run.main(argv, script_path=self.script)
        return rc, out.getvalue(), err.getvalue()

    def patch_legacy(self, wrap):
        """Load the real (verified) sealed launcher, then let `wrap(mod)` mock entry points."""
        orig = run.load_legacy
        holder = {}

        def wrapped(script_path):
            mod = orig(script_path)
            wrap(mod)
            holder["mod"] = mod
            return mod
        p = mock.patch.object(run, "load_legacy", side_effect=wrapped)
        m = p.start()
        self.addCleanup(p.stop)
        holder["mock"] = m
        return holder

    def no_legacy_load(self):
        p = mock.patch.object(run, "load_legacy", side_effect=AssertionError("legacy must not load"))
        m = p.start()
        self.addCleanup(p.stop)
        return m

    def no_docker(self):
        p = mock.patch.object(run.subprocess, "run", side_effect=AssertionError("docker must not run"))
        m = p.start()
        self.addCleanup(p.stop)
        return m

    def fake_cmd(self):
        return ["docker", "run", "--rm", "--pull", "never", "--platform", "linux/amd64", "--network", "none",
                "--read-only", "--user", "1000:1000", "--env", "OMP_NUM_THREADS=1",
                "--mount", f"type=bind,source={self.bundle}/manifest.json,target=/inputs/manifest.json,readonly",
                "--mount", f"type=bind,source={self.out_parent},target=/outputs",
                "--entrypoint", "python", run.LEGACY_IMAGE, "/app/tools/full_rebuild/pipeline.py",
                "--manifest", "/inputs/manifest.json", "--expected-manifest-sha256", self.manifest_sha,
                "--output", "/outputs/result1"]

    def fake_prepare(self, cmd=None):
        calls = []
        cmd = self.fake_cmd() if cmd is None else cmd

        def prepare(args, script_path):
            calls.append((args, script_path))
            return list(cmd), {"prices": "1" * 64}, {"pipeline.py": "2" * 64}
        return prepare, calls


class TestProfileFileAndOrder(Base):
    def test_deeply_nested_non_profile_is_short_rejection(self):
        path, psha = self.write_profile(b"[" * 2000 + b"]" * 2000)
        legacy = self.no_legacy_load()
        docker = self.no_docker()
        rc, out, err = self.call(self.argv(path, psha))
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertNotIn("Traceback", err)
        self.assertFalse(os.path.lexists(self.output))
        legacy.assert_not_called()
        docker.assert_not_called()

    def test_hash_checked_before_parse(self):
        path, _ = self.write_profile(b"{not json")
        self.no_legacy_load()
        with mock.patch.object(run, "_loads_strict", side_effect=AssertionError("parsed too early")):
            rc, out, err = self.call(self.argv(path, "f" * 64))
        self.assertEqual(rc, 2)
        self.assertIn("profile sha256 mismatch", err)
        self.assertEqual(out, "")

    def test_parse_and_schema_before_legacy_load(self):
        self.no_legacy_load()
        docker = self.no_docker()
        for data in (b'{"schema": "x", "schema": "y"}', b"{not json",
                     json.dumps(self.profile_obj(platform="linux/arm64")).encode(),
                     json.dumps(self.profile_obj(input_manifest_sha256="e" * 64)).encode()):
            path, psha = self.write_profile(data)
            rc, _, err = self.call(self.argv(path, psha))
            self.assertEqual(rc, 2, data)
            self.assertNotIn(EXPECTED_BASE, err)
        docker.assert_not_called()

    def test_error_does_not_print_profile(self):
        path, psha = self.write_profile(json.dumps(self.profile_obj(base_image="SECRET-XYZ")).encode())
        rc, out, err = self.call(self.argv(path, psha))
        self.assertEqual(rc, 2)
        self.assertNotIn("SECRET-XYZ", err + out)

    def test_profile_symlink_rejected(self):
        real, psha = self.write_profile()
        link = os.path.join(self.cfg, "link.json")
        os.symlink(real, link)
        self.no_legacy_load()
        rc, _, err = self.call(self.argv(link, psha))
        self.assertEqual(rc, 2)
        self.assertIn("cannot open", err)

    def test_profile_symlink_dir_component_rejected(self):
        _, psha = self.write_profile()
        link_dir = os.path.join(self.tmp, "cfglink")
        os.symlink(self.cfg, link_dir)
        self.no_legacy_load()
        rc, _, err = self.call(self.argv(os.path.join(link_dir, "profile.json"), psha))
        self.assertEqual(rc, 2)
        self.assertIn("symlink component", err)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "mkfifo unavailable")
    def test_profile_fifo_rejected(self):
        fifo = os.path.join(self.cfg, "fifo.json")
        os.mkfifo(fifo)
        self.no_legacy_load()
        rc, _, err = self.call(self.argv(fifo, "a" * 64))
        self.assertEqual(rc, 2)
        self.assertIn("not a regular file", err)

    def test_profile_directory_rejected(self):
        d = os.path.join(self.cfg, "dir.json")
        os.makedirs(d)
        self.no_legacy_load()
        rc, _, _ = self.call(self.argv(d, "a" * 64))
        self.assertEqual(rc, 2)

    def test_profile_size_limit(self):
        data = b" " * (run.PROFILE_MAX_BYTES + 1)
        path, psha = self.write_profile(data)
        self.no_legacy_load()
        with mock.patch.object(run, "_loads_strict", side_effect=AssertionError("parsed")):
            rc, _, err = self.call(self.argv(path, psha))
        self.assertEqual(rc, 2)
        self.assertIn("larger than", err)

    def test_profile_path_text_rejected(self):
        self.no_legacy_load()
        comma_dir = os.path.join(self.tmp, "a,b")
        os.makedirs(comma_dir)
        p1, psha = self.write_profile(directory=comma_dir)
        quote_dir = os.path.join(self.tmp, "q'x")
        os.makedirs(quote_dir)
        p2, _ = self.write_profile(directory=quote_dir)
        for bad in (p1, p2, "cfg/profile.json", self.cfg + "/./profile.json",
                    self.cfg + "/../cfg/profile.json", self.cfg + "/pro\nfile.json"):
            rc, _, _ = self.call(self.argv(bad, psha))
            self.assertEqual(rc, 2, bad)

    def test_profile_inside_output_parent_rejected(self):
        prep, calls = self.fake_prepare()
        self.patch_legacy(lambda mod: setattr(mod, "prepare", prep))
        docker = self.no_docker()
        nested = os.path.join(self.out_parent, "sub")
        os.makedirs(nested)
        for d in (self.out_parent, nested):
            path, psha = self.write_profile(directory=d)
            rc, _, err = self.call(self.argv(path, psha))
            self.assertEqual(rc, 2, d)
            self.assertIn("--output parent contains", err)
        self.assertEqual(calls, [])
        docker.assert_not_called()

    def test_relative_bundle_or_output_rejected(self):
        path, psha = self.write_profile()
        self.no_legacy_load()
        a = self.argv(path, psha)
        a[a.index("--bundle") + 1] = "bundle"
        self.assertEqual(self.call(a)[0], 2)
        a = self.argv(path, psha)
        a[a.index("--output") + 1] = "out/new"
        self.assertEqual(self.call(a)[0], 2)


class TestSealedLauncher(Base):
    def test_hash_mismatch_does_not_exec(self):
        sentinel = os.path.join(self.tmp, "executed")
        write(self.legacy_path, f"open({sentinel!r}, 'w').close()\n".encode())
        with self.assertRaises(run.LaunchError):
            run.load_legacy(self.script)
        self.assertFalse(os.path.exists(sentinel))
        path, psha = self.write_profile()
        docker = self.no_docker()
        rc, _, err = self.call(self.argv(path, psha, dry=True))
        self.assertEqual(rc, 2)
        self.assertIn("sealed launcher sha256 mismatch", err)
        self.assertFalse(os.path.exists(sentinel))
        docker.assert_not_called()

    def test_hardcoded_hash_is_enforced(self):
        with mock.patch.object(run, "LEGACY_SHA256", "0" * 64):
            with self.assertRaises(run.LaunchError):
                run.load_legacy(self.script)

    def test_sealed_symlink_rejected(self):
        elsewhere = os.path.join(self.tmp, "copy.py")
        write(elsewhere, LEGACY_BYTES)
        os.remove(self.legacy_path)
        os.symlink(elsewhere, self.legacy_path)
        with self.assertRaises(run.LaunchError):
            run.load_legacy(self.script)

    def test_wrong_install_layout(self):
        other = os.path.join(self.tmp, "elsewhere", "run.py")
        os.makedirs(os.path.dirname(other))
        write(other, b"#\n")
        with self.assertRaises(run.LaunchError):
            run.load_legacy(other)

    def test_module_from_verified_bytes_without_reread(self):
        real_read = run._read_bounded
        reads = []

        def counting(path, what, limit):
            reads.append(path)
            return real_read(path, what, limit)
        with mock.patch.object(run, "_read_bounded", side_effect=counting), \
                mock.patch.object(run, "compile", create=True, side_effect=compile) as comp:
            mod = run.load_legacy(self.script)
        self.assertEqual(reads, [self.legacy_path])
        self.assertEqual(comp.call_count, 1)
        self.assertEqual(comp.call_args[0][0], LEGACY_BYTES)
        self.assertEqual(comp.call_args[0][1], self.legacy_path)
        self.assertEqual(mod.__file__, self.legacy_path)
        self.assertNotEqual(mod.__name__, "__main__")
        self.assertEqual(mod.IMAGE, run.LEGACY_IMAGE)
        # Disk content changes afterwards do not affect the loaded module.
        write(self.legacy_path, b"raise SystemExit(99)\n")
        self.assertTrue(callable(mod.prepare))
        self.assertEqual(mod.IMAGE, run.LEGACY_IMAGE)

    def test_sealed_file_untouched(self):
        before = os.stat(self.legacy_path)
        run.load_legacy(self.script)
        with open(self.legacy_path, "rb") as fh:
            self.assertEqual(fh.read(), LEGACY_BYTES)
        self.assertEqual(os.stat(self.legacy_path).st_mtime_ns, before.st_mtime_ns)


class TestImageSwapAndRun(Base):
    def setUp(self):
        super().setUp()
        self.prep, self.calls = self.fake_prepare()
        self.holder = self.patch_legacy(lambda mod: setattr(mod, "prepare", self.prep))
        self.profile, self.psha = self.write_profile()

    def test_dry_run_replaces_exactly_once(self):
        docker = self.no_docker()
        rc, out, err = self.call(self.argv(self.profile, self.psha, dry=True))
        self.assertEqual(rc, 0, err)
        docker.assert_not_called()
        self.assertFalse(os.path.lexists(self.output))
        res = json.loads(out)
        self.assertEqual(set(res), {"profile_sha256", "image", "manifest_sha256", "input_sha256",
                                    "tool_sha256", "argv", "dry_run"})
        self.assertIs(res["dry_run"], True)
        self.assertEqual(res["profile_sha256"], self.psha)
        self.assertEqual(res["image"], self.image)
        self.assertEqual(res["manifest_sha256"], self.manifest_sha)
        self.assertEqual(res["input_sha256"], {"prices": "1" * 64})
        self.assertEqual(res["tool_sha256"], {"pipeline.py": "2" * 64})
        legacy = self.fake_cmd()
        i = legacy.index(run.LEGACY_IMAGE)
        expected = list(legacy)
        expected[i] = self.image
        self.assertEqual(res["argv"], expected)
        self.assertEqual(res["argv"].count(self.image), 1)
        self.assertNotIn(run.LEGACY_IMAGE, res["argv"])
        # legacy globals untouched; prepare called with the sealed launcher path
        self.assertEqual(self.holder["mod"].IMAGE, run.LEGACY_IMAGE)
        self.assertEqual(len(self.calls), 1)
        args, script_path = self.calls[0]
        self.assertEqual(script_path, self.legacy_path)
        self.assertEqual((args.bundle, args.expected_manifest_sha256, args.output, args.dry_run),
                         (self.bundle, self.manifest_sha, self.output, True))

    def test_real_run_list_stdin_and_exit_code(self):
        with mock.patch.object(run.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 7)) as m:
            rc, out, _ = self.call(self.argv(self.profile, self.psha))
        self.assertEqual(rc, 7)
        self.assertEqual(out, "")
        self.assertEqual(m.call_count, 1)
        cmd = m.call_args[0][0]
        self.assertIsInstance(cmd, list)
        expected = self.fake_cmd()
        expected[expected.index(run.LEGACY_IMAGE)] = self.image
        self.assertEqual(cmd, expected)
        kw = m.call_args[1]
        self.assertIs(kw.get("stdin"), subprocess.DEVNULL)
        self.assertFalse(kw.get("shell", False))
        self.assertIs(kw.get("check"), False)
        self.assertFalse(self.calls[0][0].dry_run)
        self.assertFalse(os.path.lexists(self.output))

    def test_exit_code_zero_and_oserror(self):
        with mock.patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertEqual(self.call(self.argv(self.profile, self.psha))[0], 0)
        with mock.patch.object(run.subprocess, "run", side_effect=FileNotFoundError(2, "No such file")):
            rc, _, err = self.call(self.argv(self.profile, self.psha))
        self.assertEqual(rc, 2)
        self.assertIn("cannot start docker", err)


class TestSwapImageUnit(unittest.TestCase):
    IMG = "sha256:" + "b" * 64

    def cmd(self):
        return ["docker", "run", "--pull", "never", "--platform", "linux/amd64",
                "--entrypoint", "python", run.LEGACY_IMAGE, "/app/x.py", "--flag", "v"]

    def test_ok(self):
        c = self.cmd()
        new = run.swap_image(c, self.IMG)
        self.assertEqual(c, self.cmd())  # input not mutated
        self.assertEqual([a for a in new if a != self.IMG], [a for a in c if a != run.LEGACY_IMAGE])
        self.assertEqual(new.index(self.IMG), c.index(run.LEGACY_IMAGE))

    def test_fail_closed(self):
        c0 = [a for a in self.cmd() if a != run.LEGACY_IMAGE]
        c2 = self.cmd() + [run.LEGACY_IMAGE]
        c_sub = self.cmd() + ["--label", "x=" + run.LEGACY_IMAGE]
        c_pos = ["docker", "run", "--pull", "never", "--platform", "linux/amd64", run.LEGACY_IMAGE,
                 "--entrypoint", "python"]
        c_pull = [a if a != "never" else "always" for a in self.cmd()]
        c_plat = [a if a != "linux/amd64" else "linux/arm64" for a in self.cmd()]
        c_dup = self.cmd() + [self.IMG]
        for bad in (c0, c2, c_sub, c_pos, c_pull, c_plat, c_dup, "docker run", [1, 2], None):
            with self.assertRaises(run.LaunchError, msg=repr(bad)[:60]):
                run.swap_image(bad, self.IMG)


class TestImageCountInMain(Base):
    def test_zero_or_two_occurrences_fail_before_docker(self):
        docker = self.no_docker()
        legacy = self.fake_cmd()
        for cmd in ([a for a in legacy if a != run.LEGACY_IMAGE], legacy + [run.LEGACY_IMAGE]):
            prep, _ = self.fake_prepare(cmd)
            with mock.patch.object(run, "load_legacy",
                                   side_effect=self._loader(prep)):
                path, psha = self.write_profile()
                rc, out, err = self.call(self.argv(path, psha))
            self.assertEqual(rc, 2)
            self.assertIn("exactly once", err)
        docker.assert_not_called()

    def _loader(self, prep):
        orig = run.load_legacy

        def loader(script_path):
            mod = orig(script_path)
            mod.prepare = prep
            return mod
        return loader


@unittest.skipIf(hasattr(os, "getuid") and (os.getuid() == 0 or os.getgid() == 0),
                 "legacy prepare refuses uid/gid 0")
class TestRealLegacyPrepare(Base):
    """Uses the provided sealed launcher's real prepare/verify_bundle/resolve_layout."""

    def setUp(self):
        super().setUp()
        mod = run.load_legacy(self.script)
        files = {}
        for role in mod.ROLES:
            name = mod.BASENAMES[role]
            data = f"synthetic {role}\n".encode()
            write(os.path.join(self.bundle, name), data)
            files[role] = {"path": name, "sha256": sha(data)}
        tools = {}
        for name in mod.TOOL_NAMES:
            d = os.path.join(self.repo, "tools", mod.TOOL_DIRS[name])
            os.makedirs(d, exist_ok=True)
            data = f"# synthetic tool {name}\n".encode()
            write(os.path.join(d, name), data)
            tools[name] = sha(data)
        self.tools = tools
        manifest = json.dumps({"schema": mod.MANIFEST_SCHEMA, "files": files, "tools": tools},
                              sort_keys=True).encode()
        write(os.path.join(self.bundle, mod.MANIFEST_NAME), manifest)
        self.manifest_sha = sha(manifest)
        self.profile, self.psha = self.write_profile()

    def spies(self):
        rec = {"verify": [], "resolve": [], "prepare": []}

        def wrap(mod):
            ov, orl, op = mod.verify_bundle, mod.resolve_layout, mod.prepare

            def verify_bundle(bundle, expected):
                rec["verify"].append((bundle, expected))
                return ov(bundle, expected)

            def resolve_layout(script_path, tool_hashes):
                rec["resolve"].append(script_path)
                return orl(script_path, tool_hashes)

            def prepare(args, script_path):
                result = op(args, script_path)
                rec["prepare"].append((script_path, list(result[0])))
                return result
            mod.verify_bundle = verify_bundle
            mod.resolve_layout = resolve_layout
            mod.prepare = prepare
        holder = self.patch_legacy(wrap)
        return rec, holder

    def test_prepare_path_and_single_replacement(self):
        rec, holder = self.spies()
        docker = self.no_docker()
        rc, out, err = self.call(self.argv(self.profile, self.psha, dry=True))
        self.assertEqual(rc, 0, err)
        docker.assert_not_called()
        self.assertFalse(os.path.lexists(self.output))
        self.assertEqual(rec["verify"], [(self.bundle, self.manifest_sha)])
        self.assertEqual(rec["resolve"], [self.legacy_path])  # sealed path, not the wrapper path
        self.assertNotEqual(rec["resolve"][0], self.script)
        legacy_cmd = rec["prepare"][0][1]
        self.assertEqual(rec["prepare"][0][0], self.legacy_path)
        self.assertEqual(legacy_cmd.count(run.LEGACY_IMAGE), 1)
        res = json.loads(out)
        expected = list(legacy_cmd)
        expected[legacy_cmd.index(run.LEGACY_IMAGE)] = self.image
        self.assertEqual(res["argv"], expected)
        self.assertEqual(res["tool_sha256"], self.tools)
        self.assertEqual(holder["mod"].IMAGE, run.LEGACY_IMAGE)
        argv = res["argv"]
        i = argv.index(self.image)
        self.assertEqual(argv[i - 2:i], ["--entrypoint", "python"])
        self.assertIn("--pull", argv)
        self.assertEqual(argv[argv.index("--pull") + 1], "never")
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        tool_mount = os.path.join(self.repo, "tools", "full_rebuild", "pipeline.py")
        self.assertTrue(any(f"source={tool_mount}," in a for a in argv))
        self.assertTrue(any(a == f"type=bind,source={self.out_parent},target=/outputs" for a in argv))
        self.assertFalse(any(self.profile in a for a in argv))

    def test_manifest_mismatch_fails_before_docker(self):
        self.manifest_sha = "e" * 64  # CLI and profile agree, but the bundle manifest differs
        path, psha = self.write_profile(name="profile2.json")
        docker = self.no_docker()
        rc, _, err = self.call(self.argv(path, psha))
        self.assertEqual(rc, 2)
        self.assertIn("manifest sha256 mismatch", err)
        docker.assert_not_called()

    def test_existing_output_fails_before_docker(self):
        os.makedirs(self.output)
        docker = self.no_docker()
        rc, _, err = self.call(self.argv(self.profile, self.psha))
        self.assertEqual(rc, 2)
        self.assertIn("already exists", err)
        docker.assert_not_called()

    def test_output_inside_bundle_fails_before_docker(self):
        self.output = os.path.join(self.bundle, "new")
        docker = self.no_docker()
        rc, _, _ = self.call(self.argv(self.profile, self.psha))
        self.assertEqual(rc, 2)
        docker.assert_not_called()

    def test_tool_hash_mismatch_fails_before_docker(self):
        write(os.path.join(self.repo, "tools", "model_replay", "replay.py"), b"# tampered\n")
        docker = self.no_docker()
        rc, _, err = self.call(self.argv(self.profile, self.psha))
        self.assertEqual(rc, 2)
        self.assertIn("replay.py", err)
        docker.assert_not_called()

    def test_real_run_uses_list_and_returns_code(self):
        with mock.patch.object(run.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 3)) as m:
            rc, _, err = self.call(self.argv(self.profile, self.psha))
        self.assertEqual(rc, 3, err)
        cmd = m.call_args[0][0]
        self.assertEqual(cmd[0:2], ["docker", "run"])
        self.assertEqual(cmd.count(self.image), 1)
        self.assertNotIn(run.LEGACY_IMAGE, cmd)
        self.assertIs(m.call_args[1].get("stdin"), subprocess.DEVNULL)


class TestBuildFilesStatic(unittest.TestCase):
    """Static text checks of Dockerfile/.dockerignore when they sit next to this test."""

    def _read(self, name):
        p = os.path.join(HERE, name)
        if not os.path.isfile(p):
            self.skipTest(f"{name} not present next to the test")
        with open(p, encoding="utf-8") as fh:
            return fh.read()

    def test_dockerfile(self):
        text = self._read("Dockerfile")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        froms = [ln for ln in lines if ln.upper().startswith("FROM ")]
        self.assertEqual(len(froms), 2)
        for ln in froms:
            self.assertTrue(ln.startswith("FROM " + EXPECTED_BASE + " AS "), ln)
        self.assertFalse(any(ln.upper().startswith("ARG") for ln in lines))
        self.assertNotIn("# syntax", text.lower())
        low = text.lower()
        for bad in ("apt-get", "apt ", "curl", "wget", "--no-deps", "add http"):
            self.assertNotIn(bad, low)
        self.assertIn("python -m pip install --no-index --find-links=/wheels --require-hashes "
                      "--only-binary=:all: --no-cache-dir -r /requirements.lock", text)
        self.assertEqual(text.count("python -m pip check"), 2)
        self.assertIn("COPY --from=builder /opt/venv /opt/venv", text)
        self.assertEqual(lines[-2:], ["USER 1000:1000", "WORKDIR /tmp"])
        for env in ("OMP_NUM_THREADS=1", "MKL_NUM_THREADS=1", "OPENBLAS_NUM_THREADS=1",
                    "PYTHONDONTWRITEBYTECODE=1", "PATH=/opt/venv/bin:$PATH"):
            self.assertIn(env, text)
        copies = [ln for ln in lines if ln.upper().startswith("COPY")]
        self.assertEqual(sorted(copies), sorted(["COPY requirements.lock /requirements.lock",
                                                 "COPY wheelhouse/ /wheels/",
                                                 "COPY --from=builder /opt/venv /opt/venv"]))

    def test_dockerignore_allowlist(self):
        lines = [ln.strip() for ln in self._read(".dockerignore").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        self.assertEqual(lines, ["*", "!Dockerfile", "!.dockerignore", "!requirements.lock",
                                 "!wheelhouse/", "wheelhouse/*", "!wheelhouse/*.whl"])


if __name__ == "__main__":
    unittest.main()
