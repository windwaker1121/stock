#!/usr/bin/env python3
"""Clean-runtime profile launcher for the sealed full-rebuild launcher (stdlib only).

Installed layout (this file is installed as containers/clean-runtime/run.py):

    <repo>/containers/clean-runtime/run.py      <- this file
    <repo>/containers/full-rebuild/run.py       <- sealed launcher (hash hardcoded below, never modified)

Order of operations (fail-closed, exit 2 on any launcher error):
  1. own CLI (no --image, no module path); all paths absolute;
  2. profile read with O_NOFOLLOW/O_NONBLOCK, fstat regular, <= 64 KiB, no symlink path
     component, no comma/quote/control characters;
  3. profile sha256 == --expected-profile-sha256 BEFORE JSON parsing;
  4. strict JSON + exact schema clean-runtime-profile/1;
  5. sealed launcher bytes read once, sha256 == hardcoded LEGACY_SHA256, then
     exec(compile(those verified bytes)) into a fresh module (__name__ is not "__main__",
     __file__ is the real sealed launcher path); the file on disk is not read again;
  6. legacy.check_output protects the profile from the writable output parent;
  7. legacy.parse_args + legacy.prepare(args, <sealed launcher path>) re-use every bundle,
     tool-hash, output, uid and mount isolation rule unchanged;
  8. the legacy fixed image must occur exactly once in the returned argv (right after
     "--entrypoint python"); only that element is replaced by profile.image. legacy.IMAGE
     and every other flag (including --pull never) are left untouched;
  9. --dry-run prints JSON and never calls Docker or creates the output; otherwise
     subprocess.run(list, stdin=DEVNULL, no shell) and the original exit code is returned.

Nothing is built or downloaded here; no pipeline or numeric library is imported.
"""
import argparse
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import types

LEGACY_SHA256 = "2b6436cec130b5b838308f3cf7c0470c3eb58ab199663e6c4188b7c533a6a66b"
LEGACY_RELPATH = ("..", "..", "containers", "full-rebuild", "run.py")
LEGACY_IMAGE = "sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b"
LEGACY_MODULE_NAME = "sealed_full_rebuild_run"
LEGACY_MAX_BYTES = 1 << 20
BASE_IMAGE = ("python:3.11.16-slim-trixie@sha256:"
              "e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e")
PLATFORM = "linux/amd64"
PROFILE_SCHEMA = "clean-runtime-profile/1"
PROFILE_KEYS = ("schema", "image", "platform", "base_image", "requirements_sha256",
                "wheel_manifest_sha256", "input_manifest_sha256", "launcher_sha256")
PROFILE_HASH_KEYS = ("requirements_sha256", "wheel_manifest_sha256", "input_manifest_sha256",
                     "launcher_sha256")
PROFILE_MAX_BYTES = 64 * 1024
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
_UNSAFE_PATH_CHARS = set(",\"'")
_MAX_INT_DIGITS = 64


class LaunchError(Exception):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _check_hex(value, what):
    if type(value) is not str or not _HEX.match(value):
        raise LaunchError(f"{what}: expected 64 lowercase hex characters")
    return value


def _check_abs(path, what):
    if type(path) is not str or not path or not os.path.isabs(path):
        raise LaunchError(f"{what}: must be an absolute path")
    return path


def _check_path_text(path, what):
    _check_abs(path, what)
    if any(c in _UNSAFE_PATH_CHARS or ord(c) < 32 or ord(c) == 127 for c in path):
        raise LaunchError(f"{what}: path contains comma/quote/control characters; refusing")
    if os.path.normpath(path) != path:
        raise LaunchError(f"{what}: path must be normalized (no '.', '..', '//' or trailing '/')")
    return path


def _read_bounded(path, what, limit):
    """Read a regular, non-symlink file whose parent path has no symlink component."""
    parent = os.path.dirname(path)
    if os.path.realpath(parent) != parent:
        raise LaunchError(f"{what}: path contains a symlink component; refusing")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LaunchError(f"{what}: cannot open (missing, symlink or unreadable)") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LaunchError(f"{what}: not a regular file")
        if st.st_size > limit:
            raise LaunchError(f"{what}: larger than {limit} bytes")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise LaunchError(f"{what}: larger than {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _loads_strict(data):
    """Strict JSON: duplicate keys, NaN/Infinity, float overflow and huge ints are rejected.

    Error messages never echo document content."""
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    def const(_name):
        raise ValueError("non-finite constant")

    def flt(text):
        v = float(text)
        if not math.isfinite(v):
            raise ValueError("float overflow")
        return v

    def integer(text):
        if len(text.lstrip("-")) > _MAX_INT_DIGITS:
            raise ValueError("integer overflow")
        return int(text)
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=const,
                          parse_float=flt, parse_int=integer)
    except UnicodeDecodeError as exc:
        raise LaunchError("profile: not valid UTF-8") from exc
    except RecursionError as exc:
        raise LaunchError("profile: JSON nesting exceeds parser limit") from exc
    except ValueError as exc:
        reason = str(exc) if str(exc) in ("duplicate key", "non-finite constant", "float overflow",
                                          "integer overflow") else "syntax error"
        raise LaunchError(f"profile: invalid strict JSON ({reason})") from exc


def validate_profile(obj, expected_manifest_sha):
    if not isinstance(obj, dict) or set(obj) != set(PROFILE_KEYS):
        raise LaunchError(f"profile: keys must be exactly {sorted(PROFILE_KEYS)}")
    for k in PROFILE_KEYS:
        if type(obj[k]) is not str:
            raise LaunchError(f"profile: {k} must be a string")
    if obj["schema"] != PROFILE_SCHEMA:
        raise LaunchError(f"profile: schema must be {PROFILE_SCHEMA!r}")
    if not _IMAGE_ID.match(obj["image"]):
        raise LaunchError("profile: image must be a local image ID sha256:<64 lowercase hex>")
    if obj["image"] == LEGACY_IMAGE:
        raise LaunchError("profile: image must be the clean-runtime image, not the legacy image")
    if obj["platform"] != PLATFORM:
        raise LaunchError(f"profile: platform must be {PLATFORM!r}")
    if obj["base_image"] != BASE_IMAGE:
        raise LaunchError("profile: base_image must be the fixed pinned base image")
    for k in PROFILE_HASH_KEYS:
        _check_hex(obj[k], f"profile {k}")
    if obj["launcher_sha256"] != LEGACY_SHA256:
        raise LaunchError("profile: launcher_sha256 does not match the sealed launcher hash")
    if obj["input_manifest_sha256"] != expected_manifest_sha:
        raise LaunchError("profile: input_manifest_sha256 does not match --expected-manifest-sha256")
    return dict(obj)


def read_profile(path, expected_profile_sha, expected_manifest_sha):
    """Hash is verified on the raw bytes before any JSON parsing."""
    _check_path_text(path, "--profile")
    data = _read_bounded(path, "profile", PROFILE_MAX_BYTES)
    got = _sha(data)
    if got != expected_profile_sha:
        raise LaunchError("profile sha256 mismatch; refusing to parse it")
    return validate_profile(_loads_strict(data), expected_manifest_sha), got


def sealed_launcher_path(script_path):
    script = os.path.abspath(script_path)
    sdir = os.path.dirname(script)
    if (os.path.basename(script) != "run.py" or os.path.basename(sdir) != "clean-runtime"
            or os.path.basename(os.path.dirname(sdir)) != "containers"):
        raise LaunchError("launcher must be installed as <repo>/containers/clean-runtime/run.py")
    if os.path.islink(script) or os.path.realpath(sdir) != sdir:
        raise LaunchError("launcher path must not contain symlinks")
    return os.path.normpath(os.path.join(sdir, *LEGACY_RELPATH))


def load_legacy(script_path):
    """Read the sealed launcher once, verify the hardcoded hash, exec the verified bytes."""
    path = sealed_launcher_path(script_path)
    data = _read_bounded(path, "sealed launcher", LEGACY_MAX_BYTES)
    if _sha(data) != LEGACY_SHA256:
        raise LaunchError("sealed launcher sha256 mismatch; refusing to execute it")
    code = compile(data, path, "exec", dont_inherit=True)
    mod = types.ModuleType(LEGACY_MODULE_NAME)
    mod.__file__ = path
    exec(code, mod.__dict__)
    for name in ("IMAGE", "LaunchError", "parse_args", "check_output", "prepare"):
        if not hasattr(mod, name):
            raise LaunchError(f"sealed launcher lacks {name}")
    if mod.IMAGE != LEGACY_IMAGE:
        raise LaunchError("sealed launcher IMAGE is not the expected legacy image")
    return mod


def _has_pair(cmd, flag, value):
    return any(cmd[i] == flag and cmd[i + 1] == value for i in range(len(cmd) - 1))


def swap_image(cmd, image):
    if not isinstance(cmd, list) or not all(type(a) is str for a in cmd):
        raise LaunchError("legacy prepare returned an unexpected argv")
    hits = [i for i, a in enumerate(cmd) if a == LEGACY_IMAGE]
    if len(hits) != 1 or sum(a.count(LEGACY_IMAGE) for a in cmd) != 1:
        raise LaunchError("legacy image must appear exactly once in the legacy argv")
    i = hits[0]
    if i < 2 or cmd[i - 2:i] != ["--entrypoint", "python"]:
        raise LaunchError("legacy image is not in the expected image position")
    if not _has_pair(cmd, "--pull", "never") or not _has_pair(cmd, "--platform", PLATFORM):
        raise LaunchError("legacy argv lacks --pull never / --platform linux/amd64")
    if any(image in a for a in cmd):
        raise LaunchError("profile image already present in legacy argv")
    out = list(cmd)
    out[i] = image
    return out


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="run.py", allow_abbrev=False,
        description="Run the sealed full-rebuild launcher with a verified clean-runtime image profile.")
    p.add_argument("--profile", required=True, help="ABSOLUTE path of the clean-runtime profile JSON")
    p.add_argument("--expected-profile-sha256", required=True)
    p.add_argument("--bundle", required=True, help="ABSOLUTE bundle directory (manifest.json + inputs)")
    p.add_argument("--expected-manifest-sha256", required=True)
    p.add_argument("--output", required=True, help="ABSOLUTE NEW output directory (parent must exist)")
    p.add_argument("--dry-run", action="store_true", help="validate and print the docker argv only")
    return p.parse_args(argv)


def _fail(exc):
    msg = " ".join(str(exc).split())[:240]
    print(f"FAILED (clean-runtime launcher, fail-closed): {msg}", file=sys.stderr)
    return 2


def main(argv=None, script_path=None):
    args = parse_args(argv)
    legacy = None
    try:
        _check_abs(args.profile, "--profile")
        _check_abs(args.bundle, "--bundle")
        _check_abs(args.output, "--output")
        exp_profile = _check_hex(args.expected_profile_sha256, "--expected-profile-sha256")
        exp_manifest = _check_hex(args.expected_manifest_sha256, "--expected-manifest-sha256")
        profile, profile_sha = read_profile(args.profile, exp_profile, exp_manifest)
        legacy = load_legacy(script_path or __file__)
        sealed_path = legacy.__file__
        legacy_argv = ["--bundle=" + args.bundle, "--expected-manifest-sha256=" + exp_manifest,
                       "--output=" + args.output] + (["--dry-run"] if args.dry_run else [])
        legacy_args = legacy.parse_args(legacy_argv)
        legacy.check_output(args.output, [args.profile], [])
        cmd, hashes, tool_hashes = legacy.prepare(legacy_args, sealed_path)
        new_cmd = swap_image(cmd, profile["image"])
    except Exception as exc:  # only launcher errors are reported; anything else propagates
        known = (LaunchError,) + ((legacy.LaunchError,) if legacy is not None else ())
        if not isinstance(exc, known):
            raise
        return _fail(exc)
    if args.dry_run:
        print(json.dumps({"profile_sha256": profile_sha, "image": profile["image"],
                          "manifest_sha256": exp_manifest, "input_sha256": hashes,
                          "tool_sha256": tool_hashes, "argv": new_cmd, "dry_run": True},
                         indent=1, sort_keys=True))
        return 0
    try:
        proc = subprocess.run(new_cmd, check=False, stdin=subprocess.DEVNULL)
    except OSError as exc:
        return _fail(LaunchError(f"cannot start docker: {exc.strerror}"))
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
