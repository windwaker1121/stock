#!/usr/bin/env python3
"""Host launcher for monthly.py in the fixed offline container (standard library only).

Installed layout (this file is installed as containers/monthly-offline/run.py):

    <repo>/containers/monthly-offline/run.py
    <repo>/tools/monthly_offline/monthly.py
    <repo>/tools/preprocessing_variants/variants.py
    <repo>/tools/model_replay/replay.py

The manifest and its five inputs are read and hash-verified on the host BEFORE
docker is invoked (same strict schema/path/hash rules as monthly.py, without
importing numpy/variants). Only explicit files are bind-mounted read-only; the
bundle directory is never mounted, nothing (e.g. .env) is copied. The image is a
fixed LOCAL image ID used with --pull never; it is not a registry reference.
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
from pathlib import Path

# Exactly as specified by the task (note: 63 hex digits after "sha256:"; see README).
IMAGE = "sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b"
MANIFEST_SCHEMA = "monthly-offline-input/1"
ROLES = ("contract", "package", "reference", "model", "source")
BASENAMES = {"contract": "contract.json", "package": "package.json", "reference": "reference.json",
             "model": "model.json", "source": "source.parquet"}
MANIFEST_NAME = "manifest.json"
TOOL_LAYOUT = (("monthly.py", ("tools", "monthly_offline", "monthly.py"), "/tool/monthly.py"),
               ("variants.py", ("tools", "preprocessing_variants", "variants.py"), "/variants/variants.py"),
               ("replay.py", ("tools", "model_replay", "replay.py"), "/replay/replay.py"))
ENV = (("OMP_NUM_THREADS", "1"), ("MKL_NUM_THREADS", "1"), ("OPENBLAS_NUM_THREADS", "1"),
       ("PYTHONDONTWRITEBYTECODE", "1"), ("MPLCONFIGDIR", "/tmp/matplotlib"),
       ("PYTHONPATH", "/tool:/variants:/replay"))
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_SAFE_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_UNSAFE_PATH_CHARS = set(',"\'')


class LaunchError(Exception):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _check_hex(value, what):
    if type(value) is not str or not _HEX.match(value):
        raise LaunchError(f"{what}: expected 64 lowercase hex characters")
    return value


def _loads_strict(data):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError(f"duplicate JSON key {k!r}")
            out[k] = v
        return out

    def const(name):
        raise ValueError(f"non-finite JSON constant {name}")

    def flt(text):
        v = float(text)
        if not math.isfinite(v):
            raise ValueError(f"non-finite JSON number {text[:40]}")
        return v
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=const, parse_float=flt)
    except (UnicodeDecodeError, ValueError) as exc:
        raise LaunchError(f"manifest: invalid JSON: {exc}") from exc


def _read_regular(path, what):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LaunchError(f"{what}: cannot open (missing, symlink or unreadable): {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchError(f"{what}: not a regular file")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _check_mount_path(path, what):
    if any(c in _UNSAFE_PATH_CHARS or ord(c) < 32 or ord(c) == 127 for c in path):
        raise LaunchError(f"{what}: path contains characters unsafe for docker --mount (comma/quote/control): "
                          "refusing")
    return path


def _real_dir(path, what):
    """Absolute directory path without any symlink component."""
    ab = os.path.abspath(path)
    if os.path.islink(ab) or not os.path.isdir(ab):
        raise LaunchError(f"{what}: must be an existing directory (not a symlink)")
    if os.path.realpath(ab) != ab:
        raise LaunchError(f"{what}: path contains a symlink component; refusing")
    return _check_mount_path(ab, what)


def _within(child, parent):
    return os.path.commonpath([child, parent]) == parent


def validate_manifest(obj):
    if not isinstance(obj, dict) or set(obj) != {"schema", "files"}:
        raise LaunchError("manifest: top-level keys must be exactly ['schema', 'files']")
    if type(obj["schema"]) is not str or obj["schema"] != MANIFEST_SCHEMA:
        raise LaunchError(f"manifest: schema must be {MANIFEST_SCHEMA!r}")
    files = obj["files"]
    if not isinstance(files, dict) or set(files) != set(ROLES):
        raise LaunchError(f"manifest: files must contain exactly {list(ROLES)}")
    out = {}
    for role in ROLES:
        e = files[role]
        if not isinstance(e, dict) or set(e) != {"path", "sha256"}:
            raise LaunchError(f"manifest: files.{role} must have exactly ['path', 'sha256']")
        if type(e["path"]) is not str or e["path"] != BASENAMES[role]:
            raise LaunchError(f"manifest: files.{role}.path must be the literal basename {BASENAMES[role]!r}")
        out[role] = _check_hex(e["sha256"], f"manifest files.{role}.sha256")
    return out


def verify_bundle(bundle, expected_manifest_sha):
    """Hash manifest before parsing; then hash all five inputs. Returns (paths, hashes)."""
    bdir = _real_dir(bundle, "--bundle")
    mpath = os.path.join(bdir, MANIFEST_NAME)
    data = _read_regular(mpath, MANIFEST_NAME)
    got = _sha(data)
    if got != expected_manifest_sha:
        raise LaunchError(f"manifest sha256 mismatch: got {got}, expected {expected_manifest_sha}")
    hashes = validate_manifest(_loads_strict(data))
    paths = {"manifest": mpath}
    for role in ROLES:
        p = os.path.join(bdir, BASENAMES[role])
        h = _sha(_read_regular(p, BASENAMES[role]))
        if h != hashes[role]:
            raise LaunchError(f"{BASENAMES[role]}: sha256 mismatch: got {h}, expected {hashes[role]}")
        paths[role] = p
    return bdir, paths, hashes


def resolve_layout(script_path):
    script = Path(script_path).resolve()
    if script.name != "run.py" or script.parent.name != "monthly-offline" or script.parents[1].name != "containers":
        raise LaunchError("launcher must be installed as <repo>/containers/monthly-offline/run.py")
    root = script.parents[2]
    tools = {}
    for name, parts, target in TOOL_LAYOUT:
        p = str(root.joinpath(*parts))
        _real_dir(os.path.dirname(p), f"tool directory for {name}")
        _read_regular(p, name)  # must be a regular, non-symlink, readable file
        tools[name] = (p, target)
    return tools


def check_output(output, protected_files, protected_dirs):
    out = os.path.abspath(output)
    base = os.path.basename(out)
    if not _SAFE_BASENAME.match(base) or base in (".", ".."):
        raise LaunchError("--output basename must match [A-Za-z0-9][A-Za-z0-9._-]*")
    if os.path.lexists(out):
        raise LaunchError("--output already exists (including broken symlinks); refusing to overwrite")
    parent = _real_dir(os.path.dirname(out), "--output parent")
    if parent == os.path.sep:
        raise LaunchError("--output parent must not be the filesystem root")
    for p in list(protected_files) + list(protected_dirs):
        if _within(p, parent):
            raise LaunchError("--output parent overlaps (contains) an input or tool location; refusing")
    for d in protected_dirs:
        if _within(parent, d):
            raise LaunchError("--output parent lies inside the bundle or a tool directory; refusing")
    return parent, base


def build_command(paths, tools, out_parent, out_base, expected_sha, uid, gid):
    argv = ["docker", "run", "--rm", "--pull", "never", "--platform", "linux/amd64", "--network", "none",
            "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", f"{uid}:{gid}", "--memory", "2g", "--cpus", "1",
            "--pids-limit", "64"]
    for k, v in ENV:
        argv += ["--env", f"{k}={v}"]
    ro = [(paths["manifest"], "/inputs/manifest.json")]
    ro += [(paths[r], f"/inputs/{BASENAMES[r]}") for r in ROLES]
    ro += [tools[name] for name, _, _ in TOOL_LAYOUT]
    for src, dst in ro:
        argv += ["--mount", f"type=bind,source={_check_mount_path(src, dst)},target={dst},readonly"]
    argv += ["--mount", f"type=bind,source={out_parent},target=/out"]
    argv += ["--entrypoint", "python", IMAGE, "/tool/monthly.py", "--manifest", "/inputs/manifest.json",
             "--expected-manifest-sha256", expected_sha, "--output", f"/out/{out_base}"]
    return argv


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Run monthly.py in the fixed offline container.")
    p.add_argument("--bundle", required=True, help="directory containing manifest.json and the five inputs")
    p.add_argument("--expected-manifest-sha256", required=True)
    p.add_argument("--output", required=True, help="NEW output directory (parent must exist)")
    p.add_argument("--dry-run", action="store_true", help="validate and print the docker command only")
    return p.parse_args(argv)


def prepare(args, script_path):
    expected = _check_hex(args.expected_manifest_sha256, "--expected-manifest-sha256")
    uid, gid = os.getuid(), os.getgid()
    if uid == 0 or gid == 0:
        raise LaunchError("refusing to run as uid/gid 0; the container user must be non-root")
    bdir, paths, hashes = verify_bundle(args.bundle, expected)
    tools = resolve_layout(script_path)
    files = [paths[k] for k in paths] + [t[0] for t in tools.values()]
    dirs = [bdir] + [os.path.dirname(t[0]) for t in tools.values()]
    parent, base = check_output(args.output, files, dirs)
    argv = build_command(paths, tools, parent, base, expected, uid, gid)
    return argv, hashes


def main(argv=None, script_path=None):
    args = parse_args(argv)
    try:
        cmd, hashes = prepare(args, script_path or __file__)
    except LaunchError as exc:
        print(f"FAILED (launcher, fail-closed): {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps({"dry_run": True, "image": IMAGE, "manifest_sha256": args.expected_manifest_sha256,
                          "input_sha256": hashes, "argv": cmd}, indent=1, sort_keys=True))
        return 0
    try:
        proc = subprocess.run(cmd, check=False, stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"FAILED (launcher): cannot start docker: {exc}", file=sys.stderr)
        return 2
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
