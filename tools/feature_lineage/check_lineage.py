#!/usr/bin/env python3
"""候選特徵來源 catalog 結構一致性檢查器（feature-lineage）。

本工具只驗證：
  * manifest 與六個固定輸入檔的 SHA-256 綁定；
  * 固定月頻 package 的少數識別欄位與 model/gate 特徵清單；
  * catalog 結構、原碼行範圍與該範圍位元組的 SHA-256；
  * TA-Lib 物件與已記錄的 metadata probe 資料是否一致。

本工具「不」證明快取由這份原碼產生、「不」計算特徵、「不」證明 point-in-time
或訓練來源。輸入原碼只以位元組讀取並雜湊，絕不 import / exec / eval。

僅使用 Python 3.11+ 標準函式庫。成功時只在 stdout 印出 JSON 報告；任何錯誤
（含意外例外）在 stderr 印出 JSON error 並以 exit code 2 結束，不寫任何檔案。
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import re
import stat
import sys
from typing import Any

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------

MANIFEST_SCHEMA = "feature-lineage-input/1"
CATALOG_SCHEMA = "feature-lineage-catalog/1"
METADATA_SCHEMA = "feature-lineage-probe/1"
REPORT_SCHEMA = "feature-lineage-report/1"

SUCCESS_STATUS = "catalog_valid_pit_unverified"
SOURCE_STATUS = "candidate_source_not_cache_provenance"

ROLE_PATHS: dict[str, str] = {
    "package": "package.json",
    "catalog": "catalog.json",
    "v3": "v3.py",
    "finlab_init": "finlab_init.py",
    "ml": "ml.py",
    "metadata": "metadata.json",
}
SOURCE_ROLES = ("v3", "finlab_init", "ml")

PACKAGE_SCHEMA_VERSION = 1
PACKAGE_BASELINE_MODE = "legacy_compatibility"
PACKAGE_PREPROCESSING_ID = "v3-exp-ratio-f64-gate89-model49-v1"
MODEL_FEATURE_COUNT = 49
GATE_FEATURE_COUNT = 89

CATALOG_KEYS = (
    "schema",
    "source_status",
    "claims",
    "model_features",
    "gate_features",
    "features",
    "risks",
)
CLAIM_KEYS = ("cache_provenance_verified", "point_in_time_verified", "feature_values_rebuilt")
FEATURE_KEYS = ("name", "family", "raw_inputs", "formula", "history", "talib", "evidence", "risks")
HISTORY_KEYS = ("unit", "lookback_rows", "min_observations", "finite_window_proven", "notes")
HISTORY_UNITS = ("aligned_price_rows", "aligned_revenue_rows")
EVIDENCE_KEYS = ("source", "line_start", "line_end", "sha256")
RISK_KEYS = ("id", "description", "evidence")
TALIB_KEYS = ("function", "outputs", "parameters", "lookback")
METADATA_REQUIRED_KEYS = ("schema", "runtime", "source_sha256", "functions", "sma", "probes")

FAMILIES = ("mom", "bias", "acc", "rsv", "sma", "kd", "valuation", "lagged_price", "talib")
TALIB_FAMILIES = frozenset({"sma", "kd", "talib"})
RAW_INPUTS = ("open", "close", "high", "low", "volume", "pe", "pn", "dy", "rev")
RAW_INPUT_SET = frozenset(RAW_INPUTS)

INT_LIMIT = 2**63 - 1
MAX_FILE_BYTES = 64 * 1024 * 1024

LIMITATIONS = [
    "source candidate != cache provenance",
    "package hash verifies binding not semantics",
    "metadata is recorded probe data not independently authenticated",
    "historical availability unknown",
    "no actual feature rebuild",
    "TA-Lib lookback not certified finite-history bound",
    "row lags not calendar/trading days",
    "formula text is author-reviewed, not machine-verified",
    "source_evidence_verified covers line range and byte hash only, not semantics",
]

_HEX64 = re.compile(r"[0-9a-f]{64}")
_SMA_KEY = re.compile(r"[1-9][0-9]*")


# ---------------------------------------------------------------------------
# 錯誤
# ---------------------------------------------------------------------------


class LineageError(Exception):
    """可預期的驗證錯誤；code 為穩定的機器可讀字串。"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _fail(code: str, detail: str) -> None:
    raise LineageError(code, detail)


# ---------------------------------------------------------------------------
# 基本型別檢查
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    """嚴格整數（拒絕 bool）。"""
    return type(value) is int


def _is_nonneg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_nonempty_str(value: Any) -> bool:
    return type(value) is str and value.strip() != ""


def _is_hex64(value: Any) -> bool:
    return type(value) is str and _HEX64.fullmatch(value) is not None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_exact_keys(obj: Any, keys: tuple[str, ...] | dict, ctx: str, code: str) -> None:
    if type(obj) is not dict:
        _fail(code, f"{ctx}: must be a JSON object")
    expected = set(keys)
    actual = set(obj)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        _fail(code, f"{ctx}: keys mismatch (missing={missing}, extra={extra})")


def _require_str_list(value: Any, ctx: str, code: str) -> list[str]:
    """非空、元素為非空字串、且唯一的 list。"""
    if type(value) is not list or not value:
        _fail(code, f"{ctx}: must be a non-empty list")
    for i, item in enumerate(value):
        if not _is_nonempty_str(item):
            _fail(code, f"{ctx}[{i}]: must be a non-empty string")
    if len(set(value)) != len(value):
        _fail(code, f"{ctx}: duplicate entries")
    return value


def _strict_equal(a: Any, b: Any) -> bool:
    """深度比較，型別必須完全相同（int/float/bool 不混同）。"""
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        if a.keys() != b.keys():
            return False
        return all(_strict_equal(a[k], b[k]) for k in a)
    if type(a) is list:
        if len(a) != len(b):
            return False
        return all(_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


# ---------------------------------------------------------------------------
# 嚴格 JSON
# ---------------------------------------------------------------------------


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite constant {name} rejected")


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("float overflow rejected")
    return value


def _parse_int(text: str) -> int:
    value = int(text)
    if value > INT_LIMIT or value < -INT_LIMIT - 1:
        raise ValueError("integer out of range rejected")
    return value


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key rejected")
        out[key] = value
    return out


def parse_json_strict(data: bytes, label: str) -> Any:
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        _fail("invalid_json", f"{label}: not valid UTF-8")
    if text.startswith("﻿"):
        _fail("invalid_json", f"{label}: UTF-8 BOM rejected")
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_constant,
            parse_float=_parse_float,
            parse_int=_parse_int,
        )
    except (ValueError, RecursionError) as exc:
        _fail("invalid_json", f"{label}: {exc}")


# ---------------------------------------------------------------------------
# 安全讀檔
# ---------------------------------------------------------------------------


def _open_dir(path: str) -> int:
    if not (os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd):
        _fail("io_error", "platform lacks dir_fd support")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        return os.open(path, flags)
    except OSError as exc:
        _fail("io_error", f"cannot open manifest directory: {exc.strerror}")


def read_regular(dir_fd: int, name: str, label: str) -> bytes:
    """讀取 dir_fd 下的一般檔案：拒絕 symlink 與非一般檔案（FIFO、目錄、裝置）。

    先 lstat，再以 O_NOFOLLOW|O_NONBLOCK 開啟並以 fstat 確認是同一個一般檔案後才讀。
    """
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        _fail("io_error", f"{label}: file not found")
    except OSError as exc:
        _fail("io_error", f"{label}: cannot stat ({exc.strerror})")
    if stat.S_ISLNK(st.st_mode):
        _fail("unsafe_path", f"{label}: symbolic link rejected")
    if not stat.S_ISREG(st.st_mode):
        _fail("unsafe_path", f"{label}: not a regular file")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _fail("unsafe_path", f"{label}: symbolic link rejected")
        _fail("io_error", f"{label}: cannot open ({exc.strerror})")
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            _fail("unsafe_path", f"{label}: file changed between stat and open")
        if fst.st_size > MAX_FILE_BYTES:
            _fail("io_error", f"{label}: file too large")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                _fail("io_error", f"{label}: file too large")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# manifest / package / metadata
# ---------------------------------------------------------------------------


def validate_manifest(manifest: Any) -> dict[str, str]:
    code = "invalid_manifest"
    _require_exact_keys(manifest, ("schema", "files"), "manifest", code)
    if manifest["schema"] != MANIFEST_SCHEMA:
        _fail(code, f"manifest.schema must be {MANIFEST_SCHEMA!r}")
    files = manifest["files"]
    _require_exact_keys(files, tuple(ROLE_PATHS), "manifest.files", code)
    hashes: dict[str, str] = {}
    for role, path in ROLE_PATHS.items():
        entry = files[role]
        ctx = f"manifest.files.{role}"
        _require_exact_keys(entry, ("path", "sha256"), ctx, code)
        if type(entry["path"]) is not str or entry["path"] != path:
            _fail(code, f"{ctx}.path must be exactly {path!r}")
        if not _is_hex64(entry["sha256"]):
            _fail(code, f"{ctx}.sha256 must be 64 lowercase hex characters")
        hashes[role] = entry["sha256"]
    return hashes


def validate_package(package: Any) -> tuple[list[str], list[str]]:
    code = "invalid_package"
    if type(package) is not dict:
        _fail(code, "package: must be a JSON object")
    version = package.get("schema_version")
    if not (_is_int(version) and version == PACKAGE_SCHEMA_VERSION):
        _fail(code, f"package.schema_version must be integer {PACKAGE_SCHEMA_VERSION}")
    if package.get("baseline_mode") != PACKAGE_BASELINE_MODE:
        _fail(code, f"package.baseline_mode must be {PACKAGE_BASELINE_MODE!r}")
    if package.get("preprocessing_id") != PACKAGE_PREPROCESSING_ID:
        _fail(code, f"package.preprocessing_id must be {PACKAGE_PREPROCESSING_ID!r}")
    model = _require_str_list(package.get("feature_names"), "package.feature_names", code)
    gate = _require_str_list(package.get("gate_features"), "package.gate_features", code)
    if len(model) != MODEL_FEATURE_COUNT:
        _fail(code, f"package.feature_names must contain {MODEL_FEATURE_COUNT} names")
    if len(gate) != GATE_FEATURE_COUNT:
        _fail(code, f"package.gate_features must contain {GATE_FEATURE_COUNT} names")
    gate_set = set(gate)
    outside = [name for name in model if name not in gate_set]
    if outside:
        _fail(code, f"package.feature_names not subset of gate_features: {outside}")
    return list(model), list(gate)


def _validate_function_entry(entry: Any, ctx: str) -> None:
    code = "invalid_metadata"
    if type(entry) is not dict:
        _fail(code, f"{ctx}: must be a JSON object")
    for key in ("input_names", "output_names", "parameters", "lookback"):
        if key not in entry:
            _fail(code, f"{ctx}: missing {key!r}")
    inputs = entry["input_names"]
    if type(inputs) is not dict or not inputs:
        _fail(code, f"{ctx}.input_names must be a non-empty object")
    for key, value in inputs.items():
        if _is_nonempty_str(value):
            continue
        if type(value) is list and value and all(_is_nonempty_str(v) for v in value):
            continue
        _fail(code, f"{ctx}.input_names[{key!r}] must be a string or list of strings")
    outputs = entry["output_names"]
    if type(outputs) is not list or not outputs or not all(_is_nonempty_str(v) for v in outputs):
        _fail(code, f"{ctx}.output_names must be a non-empty list of strings")
    if type(entry["parameters"]) is not dict:
        _fail(code, f"{ctx}.parameters must be an object")
    if not _is_nonneg_int(entry["lookback"]):
        _fail(code, f"{ctx}.lookback must be a non-negative integer")


def validate_metadata(metadata: Any, v3_sha256: str) -> tuple[dict, dict]:
    code = "invalid_metadata"
    if type(metadata) is not dict:
        _fail(code, "metadata: must be a JSON object")
    for key in METADATA_REQUIRED_KEYS:
        if key not in metadata:
            _fail(code, f"metadata: missing {key!r}")
    if metadata["schema"] != METADATA_SCHEMA:
        _fail(code, f"metadata.schema must be {METADATA_SCHEMA!r}")
    if metadata["source_sha256"] != v3_sha256:
        _fail("metadata_source_mismatch", "metadata.source_sha256 does not equal manifest v3 sha256")
    functions = metadata["functions"]
    if type(functions) is not dict:
        _fail(code, "metadata.functions must be an object")
    for name, entry in functions.items():
        _validate_function_entry(entry, f"metadata.functions[{name!r}]")
    sma = metadata["sma"]
    if type(sma) is not dict:
        _fail(code, "metadata.sma must be an object")
    for key, entry in sma.items():
        ctx = f"metadata.sma[{key!r}]"
        if _SMA_KEY.fullmatch(key) is None:
            _fail(code, f"{ctx}: key must be a positive decimal integer string")
        if type(entry) is not dict or "parameters" not in entry or "lookback" not in entry:
            _fail(code, f"{ctx}: must be an object with parameters and lookback")
        if type(entry["parameters"]) is not dict:
            _fail(code, f"{ctx}.parameters must be an object")
        if not _is_nonneg_int(entry["lookback"]):
            _fail(code, f"{ctx}.lookback must be a non-negative integer")
    return functions, sma


# ---------------------------------------------------------------------------
# 原碼與 evidence
# ---------------------------------------------------------------------------


def load_sources(raw: dict[str, bytes]) -> dict[str, list[bytes]]:
    """驗證 UTF-8 並以 bytes.splitlines(keepends=True) 切行；不做換行正規化。"""
    lines: dict[str, list[bytes]] = {}
    for role in SOURCE_ROLES:
        data = raw[role]
        try:
            data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            _fail("invalid_source", f"{role}: source is not valid UTF-8")
        lines[role] = data.splitlines(keepends=True)
    return lines


def validate_evidence(
    evidence: Any, sources: dict[str, list[bytes]], ctx: str, require_v3: bool
) -> list[dict[str, Any]]:
    code = "invalid_catalog"
    if type(evidence) is not list or not evidence:
        _fail(code, f"{ctx}.evidence must be a non-empty list")
    has_v3 = False
    out: list[dict[str, Any]] = []
    for i, ev in enumerate(evidence):
        ectx = f"{ctx}.evidence[{i}]"
        _require_exact_keys(ev, EVIDENCE_KEYS, ectx, code)
        source = ev["source"]
        if type(source) is not str or source not in SOURCE_ROLES:
            _fail(code, f"{ectx}.source must be one of {list(SOURCE_ROLES)}")
        start, end = ev["line_start"], ev["line_end"]
        if not (_is_int(start) and _is_int(end)):
            _fail(code, f"{ectx}: line_start/line_end must be integers")
        lines = sources[source]
        if not (1 <= start <= end <= len(lines)):
            _fail(code, f"{ectx}: line range {start}-{end} invalid for {source} ({len(lines)} lines)")
        if not _is_hex64(ev["sha256"]):
            _fail(code, f"{ectx}.sha256 must be 64 lowercase hex characters")
        digest = _sha256(b"".join(lines[start - 1 : end]))
        if digest != ev["sha256"]:
            _fail(code, f"{ectx}: evidence hash mismatch")
        if source == "v3":
            has_v3 = True
        out.append({"source": source, "line_start": start, "line_end": end, "sha256": digest})
    if require_v3 and not has_v3:
        _fail(code, f"{ctx}: requires at least one v3 evidence")
    return out


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------


def _validate_history(history: Any, ctx: str) -> dict[str, Any]:
    code = "invalid_catalog"
    hctx = f"{ctx}.history"
    _require_exact_keys(history, HISTORY_KEYS, hctx, code)
    unit = history["unit"]
    if type(unit) is not str or unit not in HISTORY_UNITS:
        _fail(code, f"{hctx}.unit must be one of {list(HISTORY_UNITS)}")
    for key in ("lookback_rows", "min_observations"):
        value = history[key]
        if value is not None and not _is_nonneg_int(value):
            _fail(code, f"{hctx}.{key} must be a non-negative integer or null")
    if history["min_observations"] is not None and history["min_observations"] < 1:
        _fail(code, f"{hctx}.min_observations must be >= 1 when not null")
    if type(history["finite_window_proven"]) is not bool:
        _fail(code, f"{hctx}.finite_window_proven must be a boolean")
    if not _is_nonempty_str(history["notes"]):
        _fail(code, f"{hctx}.notes must be a non-empty string")
    return {key: history[key] for key in HISTORY_KEYS}


def _flatten_input_names(input_names: dict[str, Any]) -> list[str]:
    values: set[str] = set()
    for value in input_names.values():
        if type(value) is str:
            values.add(value)
        else:
            values.update(value)
    return sorted(values)


def _validate_talib(
    talib: Any,
    family: str,
    raw_inputs: list[str],
    functions: dict,
    sma: dict,
    ctx: str,
) -> dict[str, Any] | None:
    code = "invalid_catalog"
    tctx = f"{ctx}.talib"
    if family not in TALIB_FAMILIES:
        if talib is not None:
            _fail(code, f"{tctx} must be null for family {family!r}")
        return None
    if talib is None:
        _fail(code, f"{tctx} must be an object for family {family!r}")
    _require_exact_keys(talib, TALIB_KEYS, tctx, code)
    function = talib["function"]
    if not _is_nonempty_str(function):
        _fail(code, f"{tctx}.function must be a non-empty string")
    outputs = _require_str_list(talib["outputs"], f"{tctx}.outputs", code)
    params = talib["parameters"]
    if type(params) is not dict:
        _fail(code, f"{tctx}.parameters must be an object")
    lookback = talib["lookback"]
    if not _is_nonneg_int(lookback):
        _fail(code, f"{tctx}.lookback must be a non-negative integer")

    if family == "sma" and function != "SMA":
        _fail(code, f"{tctx}: family 'sma' requires function 'SMA'")
    if family != "sma" and function == "SMA":
        _fail(code, f"{tctx}: family {family!r} must not use SMA")
    if family == "kd" and (function != "STOCH" or set(outputs) != {"slowk", "slowd"}):
        _fail(code, f"{tctx}: family 'kd' requires function 'STOCH' with outputs exactly slowk/slowd")

    if function not in functions:
        _fail(code, f"{tctx}: function {function!r} not present in metadata.functions")
    meta = functions[function]
    missing_outputs = sorted(set(outputs) - set(meta["output_names"]))
    if missing_outputs:
        _fail(code, f"{tctx}: outputs not in metadata output_names: {missing_outputs}")
    expected_inputs = _flatten_input_names(meta["input_names"])
    if raw_inputs != expected_inputs:
        _fail(code, f"{ctx}: raw_inputs do not match metadata input_names {expected_inputs}")

    if function == "SMA":
        _require_exact_keys(params, ("timeperiod",), f"{tctx}.parameters", code)
        period = params["timeperiod"]
        if not _is_int(period) or period < 1:
            _fail(code, f"{tctx}.parameters.timeperiod must be a positive integer")
        entry = sma.get(str(period))
        if entry is None:
            _fail(code, f"{tctx}: metadata.sma has no entry for timeperiod {period}")
        ref_params, ref_lookback = entry["parameters"], entry["lookback"]
    else:
        ref_params, ref_lookback = meta["parameters"], meta["lookback"]
    if not _strict_equal(params, ref_params):
        _fail(code, f"{tctx}: parameters differ from metadata (exact type/value comparison)")
    if lookback != ref_lookback:
        _fail(code, f"{tctx}: lookback differs from metadata ({lookback} != {ref_lookback})")
    return {
        "function": function,
        "outputs": list(outputs),
        "parameters": params,
        "lookback": lookback,
    }


def _validate_risks(risks: Any, sources: dict[str, list[bytes]]) -> dict[str, str]:
    code = "invalid_catalog"
    if type(risks) is not list:
        _fail(code, "catalog.risks must be a list")
    registry: dict[str, str] = {}
    for i, risk in enumerate(risks):
        ctx = f"catalog.risks[{i}]"
        _require_exact_keys(risk, RISK_KEYS, ctx, code)
        rid = risk["id"]
        if not _is_nonempty_str(rid):
            _fail(code, f"{ctx}.id must be a non-empty string")
        if rid in registry:
            _fail(code, f"{ctx}: duplicate risk id {rid!r}")
        if not _is_nonempty_str(risk["description"]):
            _fail(code, f"{ctx}.description must be a non-empty string")
        validate_evidence(risk["evidence"], sources, ctx, require_v3=False)
        registry[rid] = risk["description"]
    return registry


def validate_catalog(
    catalog: Any,
    model: list[str],
    gate: list[str],
    sources: dict[str, list[bytes]],
    functions: dict,
    sma: dict,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    code = "invalid_catalog"
    _require_exact_keys(catalog, CATALOG_KEYS, "catalog", code)
    if catalog["schema"] != CATALOG_SCHEMA:
        _fail(code, f"catalog.schema must be {CATALOG_SCHEMA!r}")
    if catalog["source_status"] != SOURCE_STATUS:
        _fail(code, f"catalog.source_status must be {SOURCE_STATUS!r}")
    claims = catalog["claims"]
    _require_exact_keys(claims, CLAIM_KEYS, "catalog.claims", code)
    for key in CLAIM_KEYS:
        if claims[key] is not False:
            _fail(code, f"catalog.claims.{key} must be exactly false")
    if not _strict_equal(catalog["model_features"], model):
        _fail(code, "catalog.model_features must equal package.feature_names (same order)")
    if not _strict_equal(catalog["gate_features"], gate):
        _fail(code, "catalog.gate_features must equal package.gate_features (same order)")

    registry = _validate_risks(catalog["risks"], sources)

    features = catalog["features"]
    if type(features) is not list:
        _fail(code, "catalog.features must be a list")
    if len(features) < GATE_FEATURE_COUNT:
        _fail(code, f"catalog.features must contain at least {GATE_FEATURE_COUNT} entries")

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for i, feature in enumerate(features):
        ctx = f"catalog.features[{i}]"
        _require_exact_keys(feature, FEATURE_KEYS, ctx, code)
        name = feature["name"]
        if not _is_nonempty_str(name):
            _fail(code, f"{ctx}.name must be a non-empty string")
        if name in seen:
            _fail(code, f"{ctx}: duplicate feature name {name!r}")
        seen.add(name)
        ctx = f"catalog.features[{i}]({name!r})"

        family = feature["family"]
        if type(family) is not str or family not in FAMILIES:
            _fail(code, f"{ctx}.family must be one of {list(FAMILIES)}")

        raw = feature["raw_inputs"]
        if type(raw) is not list or not raw:
            _fail(code, f"{ctx}.raw_inputs must be a non-empty list")
        for j, item in enumerate(raw):
            if type(item) is not str or item not in RAW_INPUT_SET:
                _fail(code, f"{ctx}.raw_inputs[{j}] must be one of {list(RAW_INPUTS)}")
        if len(set(raw)) != len(raw):
            _fail(code, f"{ctx}.raw_inputs has duplicates")
        if raw != sorted(raw):
            _fail(code, f"{ctx}.raw_inputs must be sorted")

        if not _is_nonempty_str(feature["formula"]):
            _fail(code, f"{ctx}.formula must be a non-empty string")

        history = _validate_history(feature["history"], ctx)
        evidence = validate_evidence(feature["evidence"], sources, ctx, require_v3=True)

        risk_ids = feature["risks"]
        if type(risk_ids) is not list:
            _fail(code, f"{ctx}.risks must be a list")
        for j, rid in enumerate(risk_ids):
            if type(rid) is not str or rid not in registry:
                _fail(code, f"{ctx}.risks[{j}]: unregistered risk id")
        if len(set(risk_ids)) != len(risk_ids):
            _fail(code, f"{ctx}.risks has duplicates")

        talib = _validate_talib(feature["talib"], family, list(raw), functions, sma, ctx)

        out.append(
            {
                "name": name,
                "family": family,
                "raw_inputs": list(raw),
                "history": history,
                "talib": talib,
                "risk_ids": list(risk_ids),
                "evidence": evidence,
            }
        )

    missing = [name for name in gate if name not in seen]
    if missing:
        _fail(code, f"gate features missing from catalog: {missing}")
    return out, registry


# ---------------------------------------------------------------------------
# 報告
# ---------------------------------------------------------------------------


def build_report(
    input_hashes: dict[str, str],
    model: list[str],
    gate: list[str],
    features: list[dict[str, Any]],
    registry: dict[str, str],
) -> dict[str, Any]:
    model_index = {name: i for i, name in enumerate(model)}
    gate_index = {name: i for i, name in enumerate(gate)}
    scopes = ("all", "gate", "model")

    counts_by_family = {scope: {family: 0 for family in FAMILIES} for scope in scopes}
    usage: dict[str, dict[str, list[str]]] = {
        raw: {scope: [] for scope in scopes} for raw in RAW_INPUTS
    }
    risk_counts = {rid: {scope: 0 for scope in scopes} for rid in registry}

    per_feature: list[dict[str, Any]] = []
    for feature in features:
        name = feature["name"]
        in_model = name in model_index
        in_gate = name in gate_index
        active = ["all"] + (["gate"] if in_gate else []) + (["model"] if in_model else [])
        for scope in active:
            counts_by_family[scope][feature["family"]] += 1
            for raw in feature["raw_inputs"]:
                usage[raw][scope].append(name)
            for rid in feature["risk_ids"]:
                risk_counts[rid][scope] += 1
        per_feature.append(
            {
                "name": name,
                "family": feature["family"],
                "in_model": in_model,
                "in_gate": in_gate,
                "model_index": model_index.get(name),
                "gate_index": gate_index.get(name),
                "raw_inputs": feature["raw_inputs"],
                "history": feature["history"],
                "talib": feature["talib"],
                "risk_ids": feature["risk_ids"],
                "evidence": feature["evidence"],
                "source_evidence_verified": True,
            }
        )

    raw_input_usage = {
        raw: {
            scope: {"count": len(names), "names": sorted(names)}
            for scope, names in by_scope.items()
        }
        for raw, by_scope in usage.items()
    }
    risk_summary = [
        {"id": rid, "description": description, "affected_feature_counts": risk_counts[rid]}
        for rid, description in registry.items()
    ]
    gate_set = set(gate)
    extra = sum(1 for f in features if f["name"] not in gate_set)

    return {
        "status": SUCCESS_STATUS,
        "schema": REPORT_SCHEMA,
        "input_hashes": dict(input_hashes),
        "model_feature_count": len(model),
        "gate_feature_count": len(gate),
        "gate_only_count": len(gate) - len(model),
        "catalog_feature_count": len(features),
        "extra_non_gate_count": extra,
        "model_features": list(model),
        "gate_features": list(gate),
        "per_feature": per_feature,
        "counts_by_family": counts_by_family,
        "raw_input_usage": raw_input_usage,
        "risk_summary": risk_summary,
        "claims": {key: False for key in CLAIM_KEYS},
        "limitations": list(LIMITATIONS),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class _ArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise LineageError("usage_error", message)

    def exit(self, status: int = 0, message: str | None = None) -> None:  # type: ignore[override]
        raise LineageError("usage_error", message or "argument parsing exited")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _ArgParser(prog="check_lineage.py", add_help=False, allow_abbrev=False)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--require-pit", action="store_true")
    return parser.parse_args(argv)


def run(argv: list[str]) -> str:
    """執行完整驗證；成功回傳要印到 stdout 的 JSON 文字，否則丟出 LineageError。"""
    args = _parse_args(argv)
    expected = args.expected_manifest_sha256
    if not _is_hex64(expected):
        _fail("usage_error", "--expected-manifest-sha256 must be 64 lowercase hex characters")
    manifest_dir, manifest_name = os.path.split(args.manifest)
    if not manifest_name:
        _fail("usage_error", "--manifest must name a file")

    dir_fd = _open_dir(manifest_dir or ".")
    try:
        manifest_bytes = read_regular(dir_fd, manifest_name, "manifest")
        manifest_sha = _sha256(manifest_bytes)
        if manifest_sha != expected:
            _fail("manifest_hash_mismatch", "manifest sha256 does not match --expected-manifest-sha256")
        manifest = parse_json_strict(manifest_bytes, "manifest")
        hashes = validate_manifest(manifest)
        raw: dict[str, bytes] = {}
        for role, path in ROLE_PATHS.items():
            raw[role] = read_regular(dir_fd, path, role)
    finally:
        os.close(dir_fd)

    # 全部檔案讀完並驗證雜湊後才解析任何內容。
    for role in ROLE_PATHS:
        if _sha256(raw[role]) != hashes[role]:
            _fail("file_hash_mismatch", f"{role}: sha256 does not match manifest")

    package = parse_json_strict(raw["package"], "package")
    catalog = parse_json_strict(raw["catalog"], "catalog")
    metadata = parse_json_strict(raw["metadata"], "metadata")
    sources = load_sources(raw)

    model, gate = validate_package(package)
    functions, sma = validate_metadata(metadata, hashes["v3"])
    features, registry = validate_catalog(catalog, model, gate, sources, functions, sma)

    input_hashes = {"manifest": manifest_sha}
    input_hashes.update(hashes)
    report = build_report(input_hashes, model, gate, features, registry)
    text = json.dumps(report, sort_keys=True, allow_nan=False, ensure_ascii=True, indent=2) + "\n"

    if args.require_pit:
        _fail(
            "unavailable_feature_lineage",
            "point-in-time lineage cannot be verified by this version; catalog is structurally valid only",
        )
    return text


def _emit_error(stream: Any, code: str, detail: str) -> None:
    try:
        stream.write(json.dumps({"error": code, "detail": detail}, sort_keys=True, ensure_ascii=True) + "\n")
        stream.flush()
    except Exception:  # noqa: BLE001 - 錯誤輸出失敗時不能再做什麼
        pass


def main(argv: list[str] | None = None, stdout: Any = None, stderr: Any = None) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    try:
        text = run(list(sys.argv[1:] if argv is None else argv))
    except LineageError as exc:
        _emit_error(err, exc.code, exc.detail)
        return 2
    except Exception as exc:  # noqa: BLE001 - 意外例外不得印出成功
        _emit_error(err, "internal_error", type(exc).__name__)
        return 2
    try:
        out.write(text)
        out.flush()
    except Exception as exc:  # noqa: BLE001
        _emit_error(err, "internal_error", f"stdout write failed: {type(exc).__name__}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
