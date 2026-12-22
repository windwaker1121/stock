"""check_lineage.py 的合成測試（僅標準函式庫 unittest）。

所有輸入皆為合成資料；不需要 pandas / numpy / 模型 / TA-Lib。
執行：python3 -m unittest -v test_check_lineage.py
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import check_lineage as cl  # noqa: E402

GATE = [f"g{i:02d}" for i in range(89)]
MODEL = GATE[40:]  # 49 個；gate-only 為 g00..g39
assert len(MODEL) == 49

STOCH_PARAMS = {
    "fastk_period": 5,
    "slowk_period": 3,
    "slowk_matype": 0,
    "slowd_period": 3,
    "slowd_matype": 0,
}

# v3 第 1 行在 Fixture 中依暫存目錄產生（若被執行會寫出 marker 檔）。
V3_TAIL = [
    b"raise RuntimeError('SOURCE_EXECUTED_MARKER')\n",  # 2
    b"value_pe = close / pe\r\n",  # 3（CRLF，不得正規化）
    b"sma20 = talib.SMA(close, timeperiod=20)\n",  # 4
    b"k, d = talib.STOCH(high, low, close)\n",  # 5
    b"rsi14 = talib.RSI(close, timeperiod=14)\n",  # 6
    "label = '中文註解'\n".encode("utf-8"),  # 7
    b"tail = 1",  # 8（無結尾換行）
]
FINLAB_SRC = b"import os\nos.system('echo SOURCE_EXECUTED_MARKER')\n"
ML_SRC = b"raise SystemExit('SOURCE_EXECUTED_MARKER')\n"

IDX_SMA, IDX_KD, IDX_RSI, IDX_EXTRA1, IDX_EXTRA2 = 0, 41, 89, 90, 91


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dumps(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")


class Fixture:
    """在暫存目錄建立一組合法的合成輸入；測試可在 write() 前修改各欄位。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = root / "inputs"
        self.dir.mkdir()
        self.marker = root / "EXECUTED_MARKER"
        line1 = f"open({str(self.marker)!r}, 'w').write('executed')\n".encode("utf-8")
        self.sources = {
            "v3": b"".join([line1] + V3_TAIL),
            "finlab_init": FINLAB_SRC,
            "ml": ML_SRC,
        }
        self.package = {
            "schema_version": 1,
            "baseline_mode": "legacy_compatibility",
            "preprocessing_id": "v3-exp-ratio-f64-gate89-model49-v1",
            "feature_names": list(MODEL),
            "gate_features": list(GATE),
            "shape": [12, 89],
            "artifacts": {"model": "synthetic"},
            "row_keys": ["date", "stock_id"],
        }
        self.metadata = {
            "schema": "feature-lineage-probe/1",
            "runtime": {"talib": "synthetic-probe"},
            "source_sha256": "AUTO",
            "functions": {
                "SMA": {
                    "input_names": {"price": "close"},
                    "output_names": ["real"],
                    "parameters": {"timeperiod": 30},
                    "lookback": 29,
                },
                "STOCH": {
                    "input_names": {"prices": ["high", "low", "close"]},
                    "output_names": ["slowk", "slowd"],
                    "parameters": dict(STOCH_PARAMS),
                    "lookback": 8,
                },
                "RSI": {
                    "input_names": {"price": "close"},
                    "output_names": ["real"],
                    "parameters": {"timeperiod": 14},
                    "lookback": 14,
                },
            },
            "sma": {
                "5": {"parameters": {"timeperiod": 5}, "lookback": 4},
                "20": {"parameters": {"timeperiod": 20}, "lookback": 19},
            },
            "probes": [{"name": "synthetic"}],
        }
        self.catalog = self._build_catalog()
        self.raw_override: dict[str, bytes] = {}
        self.hash_override: dict[str, str] = {}
        self.manifest_mutator = None
        self.manifest_bytes: bytes | None = None

    def ev(self, source: str, start: int, end: int | None = None) -> dict:
        end = start if end is None else end
        lines = self.sources[source].splitlines(keepends=True)
        return {
            "source": source,
            "line_start": start,
            "line_end": end,
            "sha256": sha(b"".join(lines[start - 1 : end])),
        }

    def feature(self, name, family="valuation", raw=("close", "pe"), talib=None, evidence=None,
                risks=("common_source_gap",)) -> dict:
        return {
            "name": name,
            "family": family,
            "raw_inputs": list(raw),
            "formula": "候選描述：close 除以 pe（作者審查，非工具證明）",
            "history": {
                "unit": "aligned_price_rows",
                "lookback_rows": 0,
                "min_observations": 1,
                "finite_window_proven": True,
                "notes": "合成測試",
            },
            "talib": talib,
            "evidence": evidence if evidence is not None else [self.ev("v3", 3)],
            "risks": list(risks),
        }

    def _build_catalog(self) -> dict:
        features = [self.feature(name) for name in GATE]
        features[IDX_SMA] = self.feature(
            GATE[IDX_SMA], family="sma", raw=("close",),
            talib={"function": "SMA", "outputs": ["real"], "parameters": {"timeperiod": 20}, "lookback": 19},
            evidence=[self.ev("v3", 4)],
        )
        features[IDX_KD] = self.feature(
            GATE[IDX_KD], family="kd", raw=("close", "high", "low"),
            talib={"function": "STOCH", "outputs": ["slowk", "slowd"], "parameters": dict(STOCH_PARAMS),
                   "lookback": 8},
            evidence=[self.ev("v3", 5), self.ev("finlab_init", 1, 2)],
        )
        rsi = self.feature(
            "x_rsi14", family="talib", raw=("close",),
            talib={"function": "RSI", "outputs": ["real"], "parameters": {"timeperiod": 14}, "lookback": 14},
            evidence=[self.ev("v3", 6)],
        )
        extra1 = self.feature("x_extra1", raw=("rev",), evidence=[self.ev("v3", 7, 8)])
        extra1["history"] = {
            "unit": "aligned_revenue_rows",
            "lookback_rows": None,
            "min_observations": None,
            "finite_window_proven": False,
            "notes": "長度未定",
        }
        extra2 = self.feature("x_extra2", risks=())
        features += [rsi, extra1, extra2]
        return {
            "schema": "feature-lineage-catalog/1",
            "source_status": "candidate_source_not_cache_provenance",
            "claims": {
                "cache_provenance_verified": False,
                "point_in_time_verified": False,
                "feature_values_rebuilt": False,
            },
            "model_features": list(MODEL),
            "gate_features": list(GATE),
            "features": features,
            "risks": [
                {"id": "common_source_gap", "description": "共同來源缺口",
                 "evidence": [self.ev("finlab_init", 1)]},
                {"id": "unused_risk", "description": "未被引用的風險", "evidence": [self.ev("ml", 1)]},
            ],
        }

    def write(self) -> tuple[Path, str]:
        metadata = copy.deepcopy(self.metadata)
        if metadata.get("source_sha256") == "AUTO":
            metadata["source_sha256"] = sha(self.sources["v3"])
        content = {
            "package": dumps(self.package),
            "catalog": dumps(self.catalog),
            "metadata": dumps(metadata),
            **self.sources,
        }
        content.update(self.raw_override)
        for role, data in content.items():
            (self.dir / cl.ROLE_PATHS[role]).write_bytes(data)
        manifest = {
            "schema": "feature-lineage-input/1",
            "files": {
                role: {"path": path, "sha256": self.hash_override.get(role, sha(content[role]))}
                for role, path in cl.ROLE_PATHS.items()
            },
        }
        if self.manifest_mutator is not None:
            self.manifest_mutator(manifest)
        mbytes = self.manifest_bytes if self.manifest_bytes is not None else dumps(manifest)
        mpath = self.dir / "manifest.json"
        mpath.write_bytes(mbytes)
        return mpath, sha(mbytes)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = Fixture(Path(tmp.name))

    @property
    def feats(self) -> list:
        return self.fx.catalog["features"]

    def invoke(self, mpath, mhash, *extra):
        out, err = io.StringIO(), io.StringIO()
        code = cl.main(["--manifest", str(mpath), "--expected-manifest-sha256", mhash, *extra],
                       stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def ok(self, *extra) -> dict:
        mpath, mhash = self.fx.write()
        code, out, err = self.invoke(mpath, mhash, *extra)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        return json.loads(out)

    def assert_failure(self, result, error, detail=None) -> dict:
        code, out, err = result
        self.assertEqual(code, 2)
        self.assertEqual(out, "", "stdout must be empty on failure")
        payload = json.loads(err)
        self.assertEqual(payload["error"], error, payload)
        if detail is not None:
            self.assertIn(detail, payload["detail"])
        return payload

    def fails(self, error, detail=None, *extra) -> dict:
        mpath, mhash = self.fx.write()
        return self.assert_failure(self.invoke(mpath, mhash, *extra), error, detail)


# ---------------------------------------------------------------------------


class ValidReportTests(Base):
    def test_counts_order_and_indices(self):
        r = self.ok()
        self.assertEqual(r["status"], "catalog_valid_pit_unverified")
        self.assertEqual(r["schema"], "feature-lineage-report/1")
        self.assertEqual(r["model_feature_count"], 49)
        self.assertEqual(r["gate_feature_count"], 89)
        self.assertEqual(r["gate_only_count"], 40)
        self.assertEqual(r["catalog_feature_count"], 92)
        self.assertEqual(r["extra_non_gate_count"], 3)
        self.assertEqual(r["model_features"], MODEL)
        self.assertEqual(r["gate_features"], GATE)
        self.assertEqual([p["name"] for p in r["per_feature"]], [f["name"] for f in self.feats])
        self.assertEqual(set(r["input_hashes"]), {"manifest", *cl.ROLE_PATHS})
        self.assertEqual(r["claims"], {"cache_provenance_verified": False, "point_in_time_verified": False,
                                       "feature_values_rebuilt": False})
        self.assertIn("row lags not calendar/trading days", r["limitations"])
        self.assertIn("source candidate != cache provenance", r["limitations"])

        pf = {p["name"]: p for p in r["per_feature"]}
        self.assertTrue(all(p["source_evidence_verified"] is True for p in r["per_feature"]))
        self.assertEqual((pf["g00"]["in_gate"], pf["g00"]["in_model"]), (True, False))
        self.assertEqual((pf["g00"]["gate_index"], pf["g00"]["model_index"]), (0, None))
        self.assertEqual((pf["g41"]["gate_index"], pf["g41"]["model_index"]), (41, 1))
        self.assertEqual((pf["x_rsi14"]["gate_index"], pf["x_rsi14"]["model_index"]), (None, None))
        self.assertFalse(pf["x_rsi14"]["in_gate"])
        # SMA 以 metadata.sma["20"] 覆寫預設 SMA(30)
        self.assertEqual(pf["g00"]["talib"]["parameters"], {"timeperiod": 20})
        self.assertEqual(pf["g00"]["talib"]["lookback"], 19)
        self.assertIsNone(pf["x_extra1"]["history"]["lookback_rows"])

        fam = r["counts_by_family"]
        self.assertEqual(fam["all"]["valuation"], 89)
        self.assertEqual((fam["all"]["sma"], fam["all"]["kd"], fam["all"]["talib"]), (1, 1, 1))
        self.assertEqual((fam["gate"]["valuation"], fam["gate"]["talib"]), (87, 0))
        self.assertEqual((fam["model"]["kd"], fam["model"]["valuation"], fam["model"]["sma"]), (1, 48, 0))
        self.assertEqual(fam["all"]["mom"], 0)

        use = r["raw_input_usage"]
        self.assertEqual(use["rev"]["all"], {"count": 1, "names": ["x_extra1"]})
        self.assertEqual(use["rev"]["gate"]["count"], 0)
        self.assertEqual(use["high"]["model"], {"count": 1, "names": ["g41"]})
        self.assertEqual((use["close"]["all"]["count"], use["close"]["gate"]["count"],
                          use["close"]["model"]["count"]), (91, 89, 49))
        self.assertEqual(use["pe"]["all"]["count"], 88)
        self.assertEqual(use["open"]["all"]["count"], 0)

        risks = {x["id"]: x["affected_feature_counts"] for x in r["risk_summary"]}
        self.assertEqual(risks["common_source_gap"], {"all": 91, "gate": 89, "model": 49})
        self.assertEqual(risks["unused_risk"], {"all": 0, "gate": 0, "model": 0})

    def test_deterministic_output_and_no_source_text(self):
        mpath, mhash = self.fx.write()
        first = self.invoke(mpath, mhash)
        second = self.invoke(mpath, mhash)
        self.assertEqual(first, second)
        out = first[1]
        self.assertEqual(out, json.dumps(json.loads(out), sort_keys=True, allow_nan=False,
                                         ensure_ascii=True, indent=2) + "\n")
        for fragment in ("SOURCE_EXECUTED_MARKER", "talib.SMA", "close / pe", "os.system"):
            self.assertNotIn(fragment, out)

    def test_no_source_execution(self):
        before = set(sys.modules)
        self.ok()
        self.assertFalse(self.fx.marker.exists())
        for name in ("v3", "finlab_init", "ml"):
            self.assertNotIn(name, set(sys.modules) - before)

    def test_input_files_unchanged(self):
        mpath, mhash = self.fx.write()

        def snapshot():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(self.fx.dir.iterdir())}

        before, root_before = snapshot(), sorted(os.listdir(self.fx.root))
        code, _, err = self.invoke(mpath, mhash)
        self.assertEqual(code, 0, err)
        self.assertEqual(snapshot(), before)
        self.assertEqual(sorted(os.listdir(self.fx.root)), root_before)

    def test_subprocess_cli(self):
        mpath, mhash = self.fx.write()
        script = str(HERE / "check_lineage.py")
        good = subprocess.run([sys.executable, "-I", script, "--manifest", str(mpath),
                               "--expected-manifest-sha256", mhash],
                              capture_output=True, text=True, timeout=120, cwd=str(self.fx.root))
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(good.stderr, "")
        self.assertEqual(json.loads(good.stdout)["status"], "catalog_valid_pit_unverified")
        bad = subprocess.run([sys.executable, "-I", script, "--manifest", str(mpath),
                              "--expected-manifest-sha256", "0" * 64],
                             capture_output=True, text=True, timeout=120, cwd=str(self.fx.root))
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(bad.stdout, "")
        self.assertEqual(json.loads(bad.stderr)["error"], "manifest_hash_mismatch")
        self.assertFalse(self.fx.marker.exists())


class CliTests(Base):
    def test_require_pit_refuses_valid_catalog(self):
        self.fails("unavailable_feature_lineage", None, "--require-pit")

    def test_require_pit_explicit_true_rejected(self):
        self.fails("usage_error", None, "--require-pit=true")

    def test_require_pit_on_invalid_catalog_still_fails(self):
        self.fx.catalog["claims"]["point_in_time_verified"] = True
        self.fails("invalid_catalog", None, "--require-pit")

    def test_usage_errors(self):
        mpath, mhash = self.fx.write()
        self.assert_failure(self.invoke(mpath, mhash.upper()), "usage_error")
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(cl.main(["--expected-manifest-sha256", mhash], stdout=out, stderr=err), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(json.loads(err.getvalue())["error"], "usage_error")
        # 不接受縮寫
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(cl.main(["--manifest", str(mpath), "--expected", mhash], stdout=out, stderr=err), 2)
        self.assertEqual(out.getvalue(), "")

    def test_unexpected_exception_never_prints_success(self):
        mpath, mhash = self.fx.write()
        with mock.patch.object(cl, "build_report", side_effect=RuntimeError("boom")):
            self.assert_failure(self.invoke(mpath, mhash), "internal_error")


class HashBeforeParseTests(Base):
    def test_manifest_hash_checked_before_parse(self):
        self.fx.manifest_bytes = b'{"schema": '
        mpath, mhash = self.fx.write()
        self.assert_failure(self.invoke(mpath, "0" * 64), "manifest_hash_mismatch")
        self.assert_failure(self.invoke(mpath, mhash), "invalid_json")

    def test_all_file_hashes_checked_before_any_parse(self):
        self.fx.raw_override["catalog"] = b"{not json"
        self.fx.hash_override["metadata"] = "f" * 64
        self.fails("file_hash_mismatch", "metadata")

    def test_bad_source_hash(self):
        self.fx.hash_override["v3"] = "a" * 64
        self.fails("file_hash_mismatch", "v3")


class StrictJsonTests(Base):
    def test_duplicate_key(self):
        text = dumps(self.fx.catalog)
        self.fx.raw_override["catalog"] = b'{"schema": "x", ' + text[1:]
        self.fails("invalid_json", "duplicate key")

    def test_nonfinite_and_overflow(self):
        cases = [
            ("metadata", b'{"x": NaN}', "non-finite"),
            ("package", b'{"x": -Infinity}', "non-finite"),
            ("package", b'{"x": 1e999}', "float overflow"),
            ("catalog", b'{"x": 1' + b"0" * 30 + b"}", "integer out of range"),
        ]
        for role, data, detail in cases:
            with self.subTest(role=role, data=data):
                self.fx.raw_override = {role: data}
                self.fails("invalid_json", detail)

    def test_invalid_utf8_json(self):
        self.fx.raw_override["package"] = b'{"x": "\xff"}'
        self.fails("invalid_json", "UTF-8")


class ManifestTests(Base):
    def _manifest_fails(self, mutator, error="invalid_manifest"):
        self.fx.manifest_mutator = mutator
        self.fails(error)

    def test_schema_and_keys(self):
        cases = {
            "extra_top": lambda m: m.update(extra=1),
            "bad_schema": lambda m: m.update(schema="feature-lineage-input/2"),
            "missing_role": lambda m: m["files"].pop("ml"),
            "extra_role": lambda m: m["files"].update(extra={"path": "x.py", "sha256": "0" * 64}),
            "entry_extra_key": lambda m: m["files"]["v3"].update(size=1),
            "upper_hash": lambda m: m["files"]["v3"].update(sha256=m["files"]["v3"]["sha256"].upper()),
            "short_hash": lambda m: m["files"]["v3"].update(sha256="ab"),
        }
        for label, mutator in cases.items():
            with self.subTest(label):
                self._manifest_fails(mutator)

    def test_path_variants_and_traversal(self):
        for path in ("./catalog.json", "../inputs/catalog.json", "sub/catalog.json", "/tmp/catalog.json",
                     "CATALOG.json", "catalog.json "):
            with self.subTest(path=path):
                self._manifest_fails(lambda m, p=path: m["files"]["catalog"].update(path=p))

    def test_symlinked_input_rejected(self):
        mpath, mhash = self.fx.write()
        outside = self.fx.root / "outside"
        outside.mkdir()
        target = self.fx.dir / "catalog.json"
        moved = outside / "catalog.json"
        target.rename(moved)
        os.symlink(moved, target)  # 內容與雜湊相同，仍須拒絕
        self.assert_failure(self.invoke(mpath, mhash), "unsafe_path", "symbolic link")

    def test_symlinked_manifest_rejected(self):
        mpath, mhash = self.fx.write()
        link = self.fx.dir / "manifest-link.json"
        os.symlink(mpath, link)
        self.assert_failure(self.invoke(link, mhash), "unsafe_path")

    def test_non_regular_files_rejected(self):
        mpath, mhash = self.fx.write()
        (self.fx.dir / "metadata.json").unlink()
        (self.fx.dir / "metadata.json").mkdir()
        self.assert_failure(self.invoke(mpath, mhash), "unsafe_path", "not a regular file")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "mkfifo unavailable")
    def test_fifo_rejected_without_blocking(self):
        mpath, mhash = self.fx.write()
        (self.fx.dir / "ml.py").unlink()
        os.mkfifo(self.fx.dir / "ml.py")
        self.assert_failure(self.invoke(mpath, mhash), "unsafe_path")


class PackageTests(Base):
    def test_invalid_packages(self):
        cases = {
            "model_not_in_gate": lambda p: p["feature_names"].__setitem__(0, "not_in_gate"),
            "model_48": lambda p: p["feature_names"].pop(),
            "gate_duplicate": lambda p: p["gate_features"].__setitem__(1, p["gate_features"][0]),
            "gate_empty_name": lambda p: p["gate_features"].__setitem__(1, ""),
            "preprocessing": lambda p: p.update(preprocessing_id="other"),
            "baseline": lambda p: p.update(baseline_mode="strict"),
            "version_bool": lambda p: p.update(schema_version=True),
            "version_float": lambda p: p.update(schema_version=1.0),
            "missing_gate": lambda p: p.pop("gate_features"),
        }
        for label, mutator in cases.items():
            with self.subTest(label):
                self.setUp()
                mutator(self.fx.package)
                self.fails("invalid_package")


class CatalogStructureTests(Base):
    def _catalog_fails(self, mutator, detail=None):
        self.setUp()
        mutator(self.fx.catalog)
        self.fails("invalid_catalog", detail)

    def test_top_level_and_claims(self):
        cases = {
            "extra_top": lambda c: c.update(extra=1),
            "missing_risks": lambda c: c.pop("risks"),
            "schema": lambda c: c.update(schema="feature-lineage-catalog/2"),
            "source_status": lambda c: c.update(source_status="cache_provenance"),
            "claims_extra": lambda c: c["claims"].update(other=False),
            "claims_int_zero": lambda c: c["claims"].update(feature_values_rebuilt=0),
            "claims_null": lambda c: c["claims"].update(point_in_time_verified=None),
        }
        for key in cl.CLAIM_KEYS:
            cases[f"claim_true_{key}"] = lambda c, k=key: c["claims"].update({k: True})
        for label, mutator in cases.items():
            with self.subTest(label):
                self._catalog_fails(mutator)

    def test_model_and_gate_lists_must_match_package(self):
        cases = {
            "model_reordered": lambda c: c["model_features"].reverse(),
            "model_extra": lambda c: c["model_features"].append("x_extra1"),
            "model_missing": lambda c: c["model_features"].pop(),
            "gate_extra": lambda c: c["gate_features"].append("x_extra1"),
            "gate_missing": lambda c: c["gate_features"].pop(0),
        }
        for label, mutator in cases.items():
            with self.subTest(label):
                self._catalog_fails(mutator)

    def test_feature_coverage_and_duplicates(self):
        self._catalog_fails(lambda c: c["features"].pop(5), "gate features missing")
        self._catalog_fails(lambda c: c["features"].__setitem__(IDX_EXTRA2, dict(c["features"][IDX_EXTRA2],
                                                                                 name="g01")),
                            "duplicate feature name")
        self._catalog_fails(lambda c: c.update(features=c["features"][:88]))

    def test_feature_fields(self):
        cases = {
            "extra_key": lambda f: f.update(pit=True),
            "missing_key": lambda f: f.pop("formula"),
            "empty_name": lambda f: f.update(name=""),
            "family": lambda f: f.update(family="momentum"),
            "raw_unsorted": lambda f: f.update(raw_inputs=["pe", "close"]),
            "raw_duplicate": lambda f: f.update(raw_inputs=["close", "close"]),
            "raw_unknown": lambda f: f.update(raw_inputs=["adj_close"]),
            "raw_empty": lambda f: f.update(raw_inputs=[]),
            "raw_not_list": lambda f: f.update(raw_inputs="close"),
            "formula_blank": lambda f: f.update(formula="   "),
        }
        for label, mutator in cases.items():
            with self.subTest(label):
                self._catalog_fails(lambda c, m=mutator: m(c["features"][1]))

    def test_history_fields(self):
        cases = {
            "lookback_bool": lambda h: h.update(lookback_rows=True),
            "lookback_negative": lambda h: h.update(lookback_rows=-1),
            "lookback_float": lambda h: h.update(lookback_rows=1.0),
            "min_obs_zero": lambda h: h.update(min_observations=0),
            "min_obs_bool": lambda h: h.update(min_observations=True),
            "finite_int": lambda h: h.update(finite_window_proven=1),
            "unit": lambda h: h.update(unit="calendar_days"),
            "extra_key": lambda h: h.update(calendar_days=5),
            "notes_empty": lambda h: h.update(notes=""),
        }
        for label, mutator in cases.items():
            with self.subTest(label):
                self._catalog_fails(lambda c, m=mutator: m(c["features"][1]["history"]))


class EvidenceTests(Base):
    def _evidence_fails(self, mutator, detail=None):
        self.setUp()
        mutator(self.fx.catalog["features"][1]["evidence"][0])
        self.fails("invalid_catalog", detail)

    def test_line_bounds_and_types(self):
        self._evidence_fails(lambda e: e.update(line_end=9), "line range")  # v3 只有 8 行
        self._evidence_fails(lambda e: e.update(line_start=0), "line range")
        self._evidence_fails(lambda e: e.update(line_start=4, line_end=3), "line range")
        self._evidence_fails(lambda e: e.update(line_start=True, line_end=True), "integers")
        self._evidence_fails(lambda e: e.update(source="metadata"))
        self._evidence_fails(lambda e: e.update(extra=1))
        self._evidence_fails(lambda e: e.update(sha256="0" * 64), "evidence hash mismatch")

    def test_newline_not_normalized(self):
        normalized = sha(b"value_pe = close / pe\n")
        self._evidence_fails(lambda e: e.update(sha256=normalized), "evidence hash mismatch")

    def test_v3_evidence_required_and_nonempty(self):
        self.fx.catalog["features"][1]["evidence"] = [self.fx.ev("finlab_init", 1)]
        self.fails("invalid_catalog", "at least one v3 evidence")
        self.setUp()
        self.fx.catalog["features"][1]["evidence"] = []
        self.fails("invalid_catalog")

    def test_invalid_utf8_source(self):
        for role in ("v3", "ml"):
            with self.subTest(role=role):
                self.setUp()
                self.fx.sources[role] = self.fx.sources[role] + b"\n\xff\xfe\n"
                self.fails("invalid_source", role)


class RiskTests(Base):
    def test_unknown_and_duplicate_feature_risks(self):
        self.feats[1]["risks"] = ["not_registered"]
        self.fails("invalid_catalog", "unregistered risk")
        self.setUp()
        self.feats[1]["risks"] = ["common_source_gap", "common_source_gap"]
        self.fails("invalid_catalog", "duplicates")

    def test_top_level_risks(self):
        self.fx.catalog["risks"].append(copy.deepcopy(self.fx.catalog["risks"][0]))
        self.fails("invalid_catalog", "duplicate risk id")
        self.setUp()
        self.fx.catalog["risks"][0]["id"] = ""
        self.fails("invalid_catalog")
        self.setUp()
        self.fx.catalog["risks"][0]["evidence"][0]["line_end"] = 99
        self.fails("invalid_catalog", "line range")
        self.setUp()
        self.fx.catalog["risks"][1]["owner"] = "x"
        self.fails("invalid_catalog")


class MetadataTests(Base):
    def test_source_hash_mismatch(self):
        self.fx.metadata["source_sha256"] = "0" * 64
        self.fails("metadata_source_mismatch")

    def test_metadata_structure(self):
        cases = {
            "schema": lambda m: m.update(schema="feature-lineage-probe/2"),
            "missing_probes": lambda m: m.pop("probes"),
            "lookback_bool": lambda m: m["functions"]["STOCH"].update(lookback=True),
            "input_names_int": lambda m: m["functions"]["RSI"].update(input_names={"price": 1}),
            "sma_key": lambda m: m["sma"].update({"05": {"parameters": {"timeperiod": 5}, "lookback": 4}}),
        }
        for label, mutator in cases.items():
            with self.subTest(label):
                self.setUp()
                mutator(self.fx.metadata)
                self.fails("invalid_metadata")


class TalibTests(Base):
    def _talib_fails(self, index, mutator, detail=None):
        self.setUp()
        mutator(self.fx.catalog["features"][index])
        self.fails("invalid_catalog", detail)

    def test_family_talib_presence(self):
        rsi_obj = copy.deepcopy(self.feats[IDX_RSI]["talib"])
        # 保存未變更的 SMA；下方 helper 會更換 fixture 並改寫它。
        sma_obj = copy.deepcopy(self.feats[IDX_SMA]["talib"])
        self._talib_fails(1, lambda f: f.update(talib=copy.deepcopy(rsi_obj), raw_inputs=["close"]),
                          "must be null")
        self._talib_fails(IDX_SMA, lambda f: f.update(talib=None), "must be an object")
        self._talib_fails(IDX_SMA, lambda f: f.update(talib=copy.deepcopy(rsi_obj)), "requires function 'SMA'")
        self._talib_fails(IDX_RSI, lambda f: f.update(talib=copy.deepcopy(sma_obj)), "must not use SMA")
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(extra=1))

    def test_kd_rules(self):
        self._talib_fails(IDX_KD, lambda f: f["talib"].update(outputs=["slowk"]), "STOCH")
        self._talib_fails(IDX_KD, lambda f: f["talib"].update(function="RSI"), "STOCH")

    def test_inputs_outputs_and_function(self):
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(outputs=["rsi"]), "outputs not in metadata")
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(outputs=["real", "real"]))
        self._talib_fails(IDX_RSI, lambda f: f.update(raw_inputs=["close", "volume"]), "raw_inputs do not match")
        self._talib_fails(IDX_KD, lambda f: f.update(raw_inputs=["close", "high"]), "raw_inputs do not match")
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(function="MACDX"), "not present")

    def test_default_parameters_and_lookback(self):
        self._talib_fails(IDX_RSI, lambda f: f["talib"]["parameters"].update(timeperiod=20), "parameters differ")
        self._talib_fails(IDX_RSI, lambda f: f["talib"]["parameters"].update(timeperiod=14.0),
                          "parameters differ")
        self._talib_fails(IDX_KD, lambda f: f["talib"]["parameters"].update(slowk_matype=False),
                          "parameters differ")
        self._talib_fails(IDX_KD, lambda f: f["talib"]["parameters"].pop("slowd_matype"), "parameters differ")
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(lookback=13), "lookback differs")
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(lookback=True))
        self._talib_fails(IDX_RSI, lambda f: f["talib"].update(lookback=-1))

    def test_sma_override(self):
        # 預設 SMA(30)/lookback 29 不得被當成 SMA(20) 的參考
        self._talib_fails(IDX_SMA, lambda f: f["talib"].update(lookback=29), "lookback differs")
        self._talib_fails(IDX_SMA, lambda f: f["talib"]["parameters"].update(timeperiod=10),
                          "metadata.sma has no entry")
        self._talib_fails(IDX_SMA, lambda f: f["talib"]["parameters"].update(matype=0))
        self._talib_fails(IDX_SMA, lambda f: f["talib"]["parameters"].update(timeperiod=True))
        self.setUp()
        self.fx.metadata["sma"]["20"]["parameters"]["timeperiod"] = 20.0
        self.fails("invalid_catalog", "parameters differ")

    def test_sma_period_5_override_valid(self):
        self.feats[IDX_SMA]["talib"]["parameters"]["timeperiod"] = 5
        self.feats[IDX_SMA]["talib"]["lookback"] = 4
        r = self.ok()
        self.assertEqual(r["per_feature"][IDX_SMA]["talib"]["lookback"], 4)


if __name__ == "__main__":
    unittest.main()
