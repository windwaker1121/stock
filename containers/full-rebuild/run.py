#!/usr/bin/env python3
"""Host launcher for tools/full_rebuild/pipeline.py in the fixed local container (stdlib only).

Installed layout (this file is installed as containers/full-rebuild/run.py):

    <repo>/containers/full-rebuild/run.py
    <repo>/tools/full_rebuild/pipeline.py
    <repo>/tools/full_features/full_features.py
    <repo>/tools/monthly_offline/monthly.py
    <repo>/tools/preprocessing_variants/variants.py
    <repo>/tools/model_replay/replay.py

On the host (no numpy/pandas needed, pipeline is NOT imported): manifest sha256 before
strict JSON, exact schema, all 8 input and 5 tool hashes, symlink/unsafe-path checks and
output placement. The container repeats every check. Each file is bind-mounted
individually read-only; the output parent is the only writable mount. The image is a
fixed LOCAL image ID used with --pull never (nothing is downloaded or built).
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

IMAGE = "sha256:c496f4ddfff039a553904d41974fb9cca84d7a881226ab357e735a5a34970c0b"
MANIFEST_SCHEMA = "full-rebuild-input/1"
MANIFEST_NAME = "manifest.json"
ROLES = ("prices", "revenues", "context", "catalog", "package", "reference", "model", "contract")
BASENAMES = {"prices": "prices.csv", "revenues": "revenues.csv", "context": "context.json",
             "catalog": "catalog.json", "package": "package.json", "reference": "reference.json",
             "model": "model.json", "contract": "contract.json"}
TOOL_NAMES = ("full_features.py", "monthly.py", "variants.py", "replay.py", "pipeline.py")
TOOL_DIRS = {"pipeline.py": "full_rebuild", "full_features.py": "full_features",
             "monthly.py": "monthly_offline", "variants.py": "preprocessing_variants",
             "replay.py": "model_replay"}
CONTAINER_TOOLS = "/app/tools"
PIPELINE_IN_CONTAINER = "/app/tools/full_rebuild/pipeline.py"
ENV = (("OMP_NUM_THREADS", "1"), ("MKL_NUM_THREADS", "1"), ("OPENBLAS_NUM_THREADS", "1"),
       ("PYTHONDONTWRITEBYTECODE", "1"))
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_SAFE_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_UNSAFE_PATH_CHARS = set(",\"'")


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
            raise ValueError("float overflow")
        return v
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=const, parse_float=flt)
    except (UnicodeDecodeError, ValueError) as exc:
        raise LaunchError(f"manifest: invalid strict JSON: {' '.join(str(exc).split())[:160]}") from exc


def _read_regular(path, what):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LaunchError(f"{what}: cannot open (missing, symlink or unreadable)") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchError(f"{what}: not a regular file")
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk)
        return h.hexdigest()
    finally:
        os.close(fd)


def _check_mount_path(path, what):
    if any(c in _UNSAFE_PATH_CHARS or ord(c) < 32 or ord(c) == 127 for c in path):
        raise LaunchError(f"{what}: path contains comma/quote/control characters; refusing")
    return path


def _real_dir(path, what):
    """Absolute existing directory whose path contains no symlink component."""
    ab = os.path.abspath(path)
    _check_mount_path(ab, what)
    if os.path.islink(ab) or not os.path.isdir(ab):
        raise LaunchError(f"{what}: must be an existing directory (not a symlink)")
    if os.path.realpath(ab) != ab:
        raise LaunchError(f"{what}: path contains a symlink component; refusing")
    return ab


def _within(child, parent):
    return os.path.commonpath([child, parent]) == parent


def validate_manifest(obj):
    if not isinstance(obj, dict) or set(obj) != {"schema", "files", "tools"}:
        raise LaunchError("manifest: top-level keys must be exactly ['files', 'schema', 'tools']")
    if type(obj["schema"]) is not str or obj["schema"] != MANIFEST_SCHEMA:
        raise LaunchError(f"manifest: schema must be {MANIFEST_SCHEMA!r}")
    files = obj["files"]
    if not isinstance(files, dict) or set(files) != set(ROLES):
        raise LaunchError(f"manifest: files must contain exactly {sorted(ROLES)}")
    out = {}
    for role in ROLES:
        e = files[role]
        if not isinstance(e, dict) or set(e) != {"path", "sha256"}:
            raise LaunchError(f"manifest: files.{role} must have exactly ['path', 'sha256']")
        if type(e["path"]) is not str or e["path"] != BASENAMES[role]:
            raise LaunchError(f"manifest: files.{role}.path must be the literal basename {BASENAMES[role]!r}")
        out[role] = _check_hex(e["sha256"], f"manifest files.{role}.sha256")
    tools = obj["tools"]
    if not isinstance(tools, dict) or set(tools) != set(TOOL_NAMES):
        raise LaunchError(f"manifest: tools must contain exactly {sorted(TOOL_NAMES)}")
    return out, {n: _check_hex(tools[n], f"manifest tools.{n}") for n in TOOL_NAMES}


def verify_bundle(bundle, expected_manifest_sha):
    bdir = _real_dir(bundle, "--bundle")
    mpath = os.path.join(bdir, MANIFEST_NAME)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(mpath, flags)
    except OSError as exc:
        raise LaunchError("manifest.json: cannot open (missing, symlink or unreadable)") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchError("manifest.json: not a regular file")
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as fh:
            data = fh.readall()
    finally:
        os.close(fd)
    got = _sha(data)
    if got != expected_manifest_sha:
        raise LaunchError(f"manifest sha256 mismatch (got {got}, expected {expected_manifest_sha})")
    hashes, tool_hashes = validate_manifest(_loads_strict(data))
    paths = {"manifest": mpath}
    for role in ROLES:
        p = os.path.join(bdir, BASENAMES[role])
        h = _read_regular(p, BASENAMES[role])
        if h != hashes[role]:
            raise LaunchError(f"{BASENAMES[role]}: sha256 mismatch (got {h}, expected {hashes[role]})")
        paths[role] = p
    return bdir, paths, hashes, tool_hashes


def resolve_layout(script_path, tool_hashes):
    script = os.path.abspath(script_path)
    sdir = _real_dir(os.path.dirname(script), "launcher directory")
    if (os.path.basename(script) != "run.py" or os.path.basename(sdir) != "full-rebuild"
            or os.path.basename(os.path.dirname(sdir)) != "containers"):
        raise LaunchError("launcher must be installed as <repo>/containers/full-rebuild/run.py")
    if os.path.islink(script):
        raise LaunchError("launcher run.py must not be a symlink")
    root = os.path.dirname(os.path.dirname(sdir))
    tools_root = _real_dir(os.path.join(root, "tools"), "tools directory")
    tools = {}
    for name in TOOL_NAMES:
        d = _real_dir(os.path.join(tools_root, TOOL_DIRS[name]), f"tool directory for {name}")
        p = os.path.join(d, name)
        h = _read_regular(p, f"tool {name}")
        if h != tool_hashes[name]:
            raise LaunchError(f"tool {name}: sha256 mismatch (got {h}, expected {tool_hashes[name]})")
        tools[name] = (p, f"{CONTAINER_TOOLS}/{TOOL_DIRS[name]}/{name}")
    return tools_root, sdir, tools


def check_output(output, protected_files, protected_dirs):
    out = os.path.abspath(output)
    base = os.path.basename(out)
    if not _SAFE_BASENAME.match(base):
        raise LaunchError("--output basename must match [A-Za-z0-9][A-Za-z0-9._-]*")
    if os.path.lexists(out):
        raise LaunchError("--output already exists (including broken symlinks); refusing to overwrite")
    parent = _real_dir(os.path.dirname(out), "--output parent")
    if parent == os.path.sep:
        raise LaunchError("--output parent must not be the filesystem root")
    for p in list(protected_files) + list(protected_dirs):
        if _within(p, parent):
            raise LaunchError("--output parent contains an input or tool location; refusing")
    for d in protected_dirs:
        if _within(parent, d):
            raise LaunchError("--output lies inside the bundle or tools tree; refusing")
    return parent, base


def build_command(paths, tools, out_parent, out_base, expected_sha, uid, gid):
    argv = ["docker", "run", "--rm", "--pull", "never", "--platform", "linux/amd64", "--network", "none", "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", f"{uid}:{gid}", "--memory", "8g",
            "--cpus", "2", "--pids-limit", "64"]
    for k, v in ENV:
        argv += ["--env", f"{k}={v}"]
    ro = [(paths["manifest"], f"/inputs/{MANIFEST_NAME}")]
    ro += [(paths[r], f"/inputs/{BASENAMES[r]}") for r in ROLES]
    ro += [tools[n] for n in TOOL_NAMES]
    for src, dst in ro:
        argv += ["--mount", f"type=bind,source={_check_mount_path(src, dst)},target={dst},readonly"]
    argv += ["--mount", f"type=bind,source={_check_mount_path(out_parent, '/outputs')},target=/outputs"]
    argv += ["--entrypoint", "python", IMAGE, PIPELINE_IN_CONTAINER, "--manifest", f"/inputs/{MANIFEST_NAME}",
             "--expected-manifest-sha256", expected_sha, "--output", f"/outputs/{out_base}"]
    return argv


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Run tools/full_rebuild/pipeline.py in the fixed offline container.")
    p.add_argument("--bundle", required=True, help="directory with manifest.json and the eight inputs")
    p.add_argument("--expected-manifest-sha256", required=True)
    p.add_argument("--output", required=True, help="NEW output directory (parent must exist)")
    p.add_argument("--dry-run", action="store_true", help="validate and print the docker argv only")
    return p.parse_args(argv)


def prepare(args, script_path):
    expected = _check_hex(args.expected_manifest_sha256, "--expected-manifest-sha256")
    uid, gid = os.getuid(), os.getgid()
    if uid == 0 or gid == 0:
        raise LaunchError("refusing to run as uid/gid 0; the container user must be non-root")
    bdir, paths, hashes, tool_hashes = verify_bundle(args.bundle, expected)
    tools_root, sdir, tools = resolve_layout(script_path, tool_hashes)
    files = list(paths.values()) + [t[0] for t in tools.values()]
    dirs = [bdir, tools_root, sdir]
    parent, base = check_output(args.output, files, dirs)
    argv = build_command(paths, tools, parent, base, expected, uid, gid)
    return argv, hashes, tool_hashes


def main(argv=None, script_path=None):
    args = parse_args(argv)
    try:
        cmd, hashes, tool_hashes = prepare(args, script_path or __file__)
    except LaunchError as exc:
        print(f"FAILED (launcher, fail-closed): {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps({"dry_run": True, "image": IMAGE, "manifest_sha256": args.expected_manifest_sha256,
                          "input_sha256": hashes, "tool_sha256": tool_hashes, "argv": cmd},
                         indent=1, sort_keys=True))
        return 0
    try:
        proc = subprocess.run(cmd, check=False, stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"FAILED (launcher): cannot start docker: {exc.strerror}", file=sys.stderr)
        return 2
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
