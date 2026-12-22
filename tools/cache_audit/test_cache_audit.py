"""Tests for cache_audit.py.  All data is synthetic and created in pytest tmp dirs."""
import hashlib
import json
import math
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cache_audit as ca  # noqa: E402


# ---------------------------------------------------------------- helpers ---

def _frame(values=None, index=None, columns=None):
    values = [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]] if values is None else values
    index = ["r0", "r1"] if index is None else index
    columns = ["a", "b", "c"] if columns is None else columns
    return pd.DataFrame(np.array(values, dtype=np.float64), index=index, columns=columns)


def _export(frame, tmp_path, name):
    path = str(tmp_path / name)
    ca.export_frame(frame, path)
    return path


def _compare(left, right, tmp_path):
    return ca.compare_snapshots(_export(left, tmp_path, "L"), _export(right, tmp_path, "R"))


def _sha(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def _run(capsys, argv):
    code = ca.main(argv)
    return code, json.loads(capsys.readouterr().out)


def _panel(rows, columns):
    index = pd.MultiIndex.from_arrays(
        [[r[0] for r in rows], pd.to_datetime([r[1] for r in rows])], names=["stock_id", "date"])
    return pd.DataFrame(np.array([r[2] for r in rows], dtype=np.float64), index=index, columns=columns)


def _assert_plain_json(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert isinstance(key, str)
            _assert_plain_json(value)
    elif isinstance(obj, list):
        for value in obj:
            _assert_plain_json(value)
    else:
        assert obj is None or type(obj) in (bool, int, float, str), type(obj)
        if type(obj) is float:
            assert math.isfinite(obj)


NAN_A, NAN_B = 0x7FF8000000000001, 0x7FF8000000000002


# ----------------------------------------------------------------- export ---

def test_roundtrip_exact_bytes_and_typed_metadata(tmp_path):
    frame = _frame()
    path = _export(frame, tmp_path, "snap")
    with open(os.path.join(path, ca.VALUES_NAME), "rb") as handle:
        assert handle.read() == np.ascontiguousarray(frame.values).astype("<f8").tobytes()
    with open(os.path.join(path, ca.META_NAME)) as handle:
        meta = json.load(handle)
    assert meta["format_version"] == 1 and meta["shape"] == [2, 3]
    assert meta["column_dtypes"] == ["float64"] * 3
    assert meta["index"]["labels"] == [[{"t": "str", "v": "r0"}], [{"t": "str", "v": "r1"}]]
    assert meta["index"]["names"] == [{"t": "none"}] and meta["index"]["structure"] == "Index"
    report = ca.compare_snapshots(path, _export(frame.copy(), tmp_path, "again"))
    assert report["status"] == "equal" and report["exact_bits_ready"] is True


def test_nan_payload_numeric_equal_but_bits_differ(tmp_path):
    one = 0x3FF0000000000000  # bits of 1.0; arrays built from raw bits, never via arithmetic
    left = _frame(np.array([[NAN_A, one]], dtype="<u8").view("<f8"), index=["r"], columns=["a", "b"])
    right = _frame(np.array([[NAN_B, one]], dtype="<u8").view("<f8"), index=["r"], columns=["a", "b"])
    lpath = _export(left, tmp_path, "L")
    with open(os.path.join(lpath, ca.VALUES_NAME), "rb") as handle:
        assert np.frombuffer(handle.read(), dtype="<u8")[0] == NAN_A
    report = ca.compare_snapshots(lpath, _export(right, tmp_path, "R"))
    assert report["status"] == "equal" and report["numeric_equal"] is True
    assert report["raw_bits_equal"] is False and report["nan_mask_equal"] is True
    assert report["differing_nan_payload_cells"] == 1 and report["differing_non_nan_bits"] == 0
    assert report["exact_bits_ready"] is False


def test_signed_zero_retained_and_reported(tmp_path):
    report = _compare(_frame([[0.0]], index=["r"], columns=["a"]),
                      _frame([[-0.0]], index=["r"], columns=["a"]), tmp_path)
    assert report["numeric_equal"] is True and report["raw_bits_equal"] is False
    assert report["differing_non_nan_bits"] == 1 and report["exact_bits_ready"] is False
    assert report["cell_examples"][0]["right_bits"] == "0x8000000000000000"


def test_changed_finite_value_is_different(tmp_path):
    changed = _frame()
    changed.iloc[1, 2] = 6.5
    report = _compare(_frame(), changed, tmp_path)
    assert report["status"] == "different" and report["metadata_equal"] is True
    assert report["differing_numeric_cells"] == 1 and report["max_abs_finite_difference"] == 0.5
    assert report["cell_examples"][0]["row"] == 1 and report["cell_examples"][0]["column"] == 2


def test_infinity_sign_difference(tmp_path):
    report = _compare(_frame([[np.inf]], index=["r"], columns=["a"]),
                      _frame([[-np.inf]], index=["r"], columns=["a"]), tmp_path)
    assert report["status"] == "different" and report["differing_numeric_cells"] == 1
    assert report["nan_mask_equal"] is True and report["max_abs_finite_difference"] is None


@pytest.mark.parametrize("axis", ["index", "columns"])
def test_order_mismatch_is_never_equal(tmp_path, axis):
    frame = _frame()
    other = frame.iloc[::-1] if axis == "index" else frame[["c", "b", "a"]]
    report = _compare(frame, other, tmp_path)
    assert report["status"] == "different" and report["metadata_equal"] is False
    diff = [d for d in report["differences"] if d["field"] == axis + ".labels"][0]
    assert diff["kind"] == "order_only" and diff["first_mismatch_position"] == 0


def test_string_vs_integer_row_labels_differ(tmp_path):
    report = _compare(_frame(index=["1", "2"]), _frame(index=[1, 2]), tmp_path)
    assert report["status"] == "different" and report["raw_bits_equal"] is True
    fields = {d["field"]: d for d in report["differences"]}
    assert fields["index.labels"]["kind"] == "labels_differ"
    assert "index.level_dtypes" in fields


def test_level_dtype_change_with_identical_bytes_not_equal(tmp_path):
    left = _frame(index=pd.Index([1, 2], dtype="int64"))
    right = _frame(index=pd.Index([1, 2], dtype=object))
    report = _compare(left, right, tmp_path)
    assert report["raw_bits_equal"] is True and report["numeric_equal"] is True
    assert report["status"] == "different" and report["exact_bits_ready"] is False
    assert [d["field"] for d in report["differences"]] == ["index.level_dtypes"]


@pytest.mark.parametrize("dtype", ["float32", "int64", "object"])
def test_non_float64_columns_rejected(tmp_path, dtype):
    frame = _frame()
    frame["b"] = frame["b"].astype(dtype)
    with pytest.raises(ca.AuditError, match="float64"):
        ca.export_frame(frame, str(tmp_path / "snap"))
    assert not os.path.exists(str(tmp_path / "snap"))


@pytest.mark.parametrize("frame, message", [
    (_frame(index=["r", "r"]), "unique"),
    (_frame(columns=["a", "a", "c"]), "unique"),
    (_frame(index=["r", None]), "null"),
    (pd.DataFrame({"a": np.array([], dtype=np.float64)}), "non-empty"),
    ("not a frame", "DataFrame"),
])
def test_invalid_frames_rejected(tmp_path, frame, message):
    with pytest.raises(ca.AuditError, match=message):
        ca.export_frame(frame, str(tmp_path / "snap"))


def test_timestamp_labels_compare_by_nanoseconds(tmp_path):
    def frame(dates):
        index = pd.MultiIndex.from_arrays([["A", "A"], dates], names=["stock_id", "date"])
        return _frame(index=index)
    base = pd.Timestamp("2020-01-02").value
    via_strings = frame(pd.to_datetime(["2020-01-02 00:00:00.000000000", "2020-01-03 00:00:00.000000000"]))
    via_ints = frame(pd.DatetimeIndex(np.array([base, base + 86400 * 10**9], dtype="datetime64[ns]")))
    report = _compare(via_strings, via_ints, tmp_path)
    assert report["status"] == "equal" and report["exact_bits_ready"] is True
    meta = ca.export_frame(via_ints, str(tmp_path / "meta_only"))
    assert meta["index"]["level_dtypes"] == ["object", "datetime64[ns]"]
    assert meta["index"]["labels"][0][1] == {"t": "timestamp_ns", "v": base}
    shifted = ca.compare_snapshots(str(tmp_path / "L"), _export(
        frame(pd.to_datetime(["2020-01-02 00:00:00.000000001", "2020-01-03 00:00:00.000000000"])),
        tmp_path, "S"))
    assert shifted["status"] == "different"
    tz = frame(pd.to_datetime(["2020-01-02", "2020-01-03"]).tz_localize("UTC"))
    with pytest.raises(ca.AuditError, match="timezone"):
        ca.export_frame(tz, str(tmp_path / "tz"))


# --------------------------------------------------------------- integrity ---

def _rewrite_meta(path, mutate, rehash):
    meta_path = os.path.join(path, ca.META_NAME)
    with open(meta_path) as handle:
        meta = json.load(handle)
    mutate(meta)
    if rehash:
        meta["metadata_sha256"] = ca._metadata_digest(meta)
    with open(meta_path, "w") as handle:
        json.dump(meta, handle)


@pytest.mark.parametrize("mutate, rehash, message", [
    (lambda m: m["index"]["labels"][0][0].update(v="zz"), False, "metadata_sha256 mismatch"),
    (lambda m: m.update(shape=[1, 3]), True, "labels according to declared shape"),
    (lambda m: m["index"].update(labels=m["index"]["labels"][:1]) or m.update(shape=[1, 3]), True,
     "truncated"),
    (lambda m: m.update(format_version=2), True, "format_version"),
    (lambda m: m["columns"]["labels"][0][0].update(t="pickle"), True, "invalid typed label"),
])
def test_metadata_tampering_raises(tmp_path, mutate, rehash, message):
    path = _export(_frame(), tmp_path, "snap")
    _rewrite_meta(path, mutate, rehash)
    with pytest.raises(ca.AuditError, match=message):
        ca.compare_snapshots(path, path)


def test_values_hash_mismatch_and_truncation_raise(tmp_path):
    flipped, truncated = _export(_frame(), tmp_path, "a"), _export(_frame(), tmp_path, "b")
    with open(os.path.join(flipped, ca.VALUES_NAME), "r+b") as handle:
        handle.seek(3)
        byte = handle.read(1)
        handle.seek(3)
        handle.write(bytes([byte[0] ^ 0x01]))
    with pytest.raises(ca.AuditError, match="sha256 mismatch"):
        ca.compare_snapshots(flipped, truncated)
    with open(os.path.join(truncated, ca.VALUES_NAME), "r+b") as handle:
        handle.truncate(40)
    with pytest.raises(ca.AuditError, match="truncated"):
        ca.compare_snapshots(truncated, truncated)


def test_export_refuses_existing_directory(tmp_path):
    target = tmp_path / "exists"
    target.mkdir()
    (target / "keep.txt").write_text("untouched")
    with pytest.raises(ca.AuditError, match="already exists"):
        ca.export_frame(_frame(), str(target))
    assert sorted(os.listdir(str(target))) == ["keep.txt"]


# --------------------------------------------------------------- diagnose ---

D1, D2, D3 = "2020-01-01", "2020-01-02", "2020-01-03"
NAN = float("nan")


def _gate_panel():
    rows = [("A", D1, [1.0, 1.0, NAN]), ("A", D2, [2.0, 1.0, 2.0]), ("A", D3, [3.0, 1.0, 3.0]),
            ("B", D1, [4.0, 1.0, NAN]), ("B", D2, [NAN, 1.0, 5.0]), ("B", D3, [6.0, 1.0, 6.0])]
    frame = _panel(rows, ["f1", "f2", "g3"])
    return frame.iloc[[5, 2, 0, 4, 1, 3]]  # unsorted input; report must sort dates


@pytest.mark.parametrize("features, gates, message", [
    (["f1", "f1"], ["f1", "f2", "g3"], "duplicate"),
    (["f1"], ["f1", "zz"], "missing"),
    (["f1", "g3"], ["f1", "f2"], "subset"),
    ([], ["f1"], "non-empty"),
    (["f1", 3], ["f1", "f2", "g3"], "strings"),
])
def test_diagnose_rejects_bad_contract_lists(features, gates, message):
    with pytest.raises(ca.AuditError, match=message):
        ca.diagnose_frame(_gate_panel(), features, gates)


def test_diagnose_gate_three_vs_model_two_extra_exclusion():
    frame = _gate_panel()
    snapshot = frame.copy(deep=True)
    report = ca.diagnose_frame(frame, ["f1", "f2"], ["f1", "f2", "g3"])
    assert frame.equals(snapshot) and list(frame.index) == list(snapshot.index)
    assert report["rows"] == {"raw": 6, "gate_kept": 3, "model_only_kept": 5, "extra_excluded": 2}
    assert [(d["date"][:10], d["raw"], d["gate_kept"], d["model_only_kept"], d["extra_excluded"])
            for d in report["per_date"]] == [(D1, 2, 0, 2, 2), (D2, 2, 1, 1, 0), (D3, 2, 2, 2, 0)]
    assert report["first_surviving_date"].startswith(D2)
    cols = {c["column"]: c for c in report["gate_columns"]}
    assert cols["g3"]["raw_missing"] == 2 and cols["g3"]["missing_on_extra_excluded_rows"] == 2
    assert cols["g3"]["available_before_first_surviving_date"] == 0
    assert cols["g3"]["first_available_date"].startswith(D2)
    assert cols["f1"]["raw_missing"] == 1 and cols["f1"]["missing_on_extra_excluded_rows"] == 0
    assert cols["f1"]["available_before_first_surviving_date"] == 2
    assert report["legacy_transform"]["rows_evaluated"] == 3


def test_diagnose_legacy_overflow_and_stable_tanh():
    rows = [("A", D1, [800.0]), ("A", D2, [np.inf]), ("A", D3, [-np.inf]), ("A", "2020-01-04", [0.5])]
    frame = _panel(rows, ["f1"])
    agg = ca.diagnose_frame(frame, ["f1"], ["f1"])["legacy_transform"]["aggregate"]
    assert agg["before_inf"] == 2 and agg["after_nan"] == 3 and agg["after_inf"] == 0
    assert agg["finite_input_to_nan"] == 1 and agg["affected_rows"] == 3 and agg["rows_with_nan"] == 3
    assert agg["stable_after_nan"] == 0 and agg["stable_after_inf"] == 0
    assert agg["legacy_nan_converted_to_finite"] == 3
    assert agg["fill_minus_1_1_changed_cells"] == 3 and agg["fill_minus_1_1_changed_rows"] == 3
    assert agg["finite_value_differences"] in (0, 1)
    assert agg["max_abs_finite_difference"] < 1e-15
    assert np.isinf(frame["f1"].values).sum() == 2  # input untouched


def test_diagnose_report_is_strict_json_with_python_scalars():
    report = ca.diagnose_frame(_gate_panel(), ["f1", "f2"], ["f1", "f2", "g3"])
    _assert_plain_json(report)
    json.dumps(report, allow_nan=False)
    empty = ca.diagnose_frame(_panel([("A", D1, [NAN])], ["f1"]), ["f1"], ["f1"])
    assert empty["first_surviving_date"] is None
    assert empty["legacy_transform"]["aggregate"]["max_abs_finite_difference"] is None
    _assert_plain_json(empty)


# -------------------------------------------------------------------- CLI ---

def test_cli_compare_equal_exit0_changed_exit2(tmp_path, capsys):
    same_a, same_b = _export(_frame(), tmp_path, "a"), _export(_frame(), tmp_path, "b")
    changed = _frame()
    changed.iloc[0, 0] = -1.0
    other = _export(changed, tmp_path, "c")
    code, payload = _run(capsys, ["compare", "--left", same_a, "--right", same_b])
    assert code == 0 and payload["status"] == "equal"
    code, payload = _run(capsys, ["compare", "--left", same_a, "--right", other])
    assert code == 2 and payload["status"] == "different"
    code, payload = _run(capsys, ["compare", "--left", same_a, "--right", str(tmp_path / "missing")])
    assert code == 2 and payload["status"] == "error"
    code, payload = _run(capsys, ["compare", "--left", same_a])
    assert code == 2 and "invalid arguments" in payload["error"]


def test_cli_pickle_flag_and_hash_checked_before_deserialization(tmp_path, monkeypatch, capsys):
    frame = _frame()
    pkl = str(tmp_path / "frame.pkl")
    frame.to_pickle(pkl)
    digest, out = _sha(pkl), str(tmp_path / "snap")
    calls = []

    def forbidden(data):
        calls.append(len(data))
        raise AssertionError("deserialization must not happen")

    monkeypatch.setattr(ca, "_load_trusted_pickle_bytes", forbidden)
    base = ["export", "--input", pkl, "--format", "pickle", "--output", out]
    code, payload = _run(capsys, base + ["--expected-sha256", digest])
    assert code == 2 and "--allow-trusted-data-pickle" in payload["error"]
    code, payload = _run(capsys, base + ["--expected-sha256", "0" * 64, "--allow-trusted-data-pickle"])
    assert code == 2 and "mismatch" in payload["error"]
    assert calls == [] and not os.path.exists(out)
    monkeypatch.undo()
    code, payload = _run(capsys, base + ["--expected-sha256", digest, "--allow-trusted-data-pickle"])
    assert code == 0 and payload["status"] == "exported"
    assert payload["info"]["source_format"] == "pickle" and payload["info"]["input_sha256"] == digest
    report = ca.compare_snapshots(out, _export(frame, tmp_path, "direct"))
    assert report["exact_bits_ready"] is True  # info excluded from equivalence


def test_cli_diagnose_rejects_non_parquet_and_existing_output(tmp_path, capsys):
    pkl = str(tmp_path / "frame.pkl")
    _gate_panel().to_pickle(pkl)
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({"feature_names": ["f1"], "gate_features": ["f1"], "other": 1}))
    out = str(tmp_path / "diag.json")
    argv = ["diagnose", "--input", pkl, "--expected-sha256", _sha(pkl), "--contract", str(contract),
            "--output", out]
    code, payload = _run(capsys, argv)
    assert code == 2 and "Parquet" in payload["error"] and not os.path.exists(out)
    open(out, "w").close()
    code, payload = _run(capsys, argv)
    assert code == 2 and "already exists" in payload["error"]


def test_cli_parquet_export_and_diagnose(tmp_path, capsys):
    pytest.importorskip("pyarrow")
    frame = _frame(index=["s1", "s2"])
    parquet = str(tmp_path / "frame.parquet")
    frame.to_parquet(parquet)
    out = str(tmp_path / "snap")
    code, payload = _run(capsys, ["export", "--input", parquet, "--format", "parquet",
                                  "--expected-sha256", _sha(parquet), "--output", out])
    assert code == 0
    assert ca.compare_snapshots(out, _export(frame, tmp_path, "direct"))["status"] == "equal"

    panel_path = str(tmp_path / "panel.parquet")
    _gate_panel().to_parquet(panel_path)
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({"feature_names": ["f1", "f2"], "gate_features": ["f1", "f2", "g3"]}))
    diag = str(tmp_path / "diag.json")
    code, payload = _run(capsys, ["diagnose", "--input", panel_path, "--expected-sha256", _sha(panel_path),
                                  "--contract", str(contract), "--output", diag])
    assert code == 0 and payload["rows"]["extra_excluded"] == 2
    with open(diag) as handle:
        assert json.load(handle)["rows"] == payload["rows"]
