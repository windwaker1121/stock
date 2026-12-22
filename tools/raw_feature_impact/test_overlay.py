import copy
import json
import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from overlay import OverlayError, apply_block  # noqa: E402

# 規格原文抄寫，刻意不從模組匯入，用來核對模組常數
SPEC_FEATURES = [
    "acc5", "acc10", "acc20", "acc60", "acc120", "acc240",
    "bias5", "bias10", "bias20", "bias60", "bias120", "bias240",
    "rsv", "rsv10", "rsv20", "rsv60", "rsv120", "rsv240",
]
COLUMNS = ["close", *SPEC_FEATURES[:9], "volume", *SPEC_FEATURES[9:]]
D1, D2 = "2024-01-02", "2024-01-03"
# source：股票外層；matrix/keys：日期外層
ROWS = [(D1, "0050"), (D2, "0050"), (D1, "2330"), (D2, "2330")]
KEYS = [[D1, "0050"], [D1, "2330"], [D2, "0050"], [D2, "2330"]]
# MATRIX[k, j] = 18k + j + 0.25
MATRIX = np.arange(4 * 18, dtype=np.float64).reshape(4, 18) + 0.25


def f64(bits):
    return np.array(bits, dtype=np.uint64).view(np.float64)


def bits(a):
    return np.ascontiguousarray(np.asarray(a, dtype=np.float64)).view(np.uint64)


def make_source(rows=ROWS, level_order=("date", "stock_id"), tz=None):
    dates = pd.DatetimeIndex([pd.Timestamp(d) for d, _ in rows])
    if tz is not None:
        dates = dates.tz_localize(tz)
    levels = {"date": dates, "stock_id": [s for _, s in rows]}
    index = pd.MultiIndex.from_arrays([levels[n] for n in level_order], names=list(level_order))
    n = len(rows)
    data = {c: np.arange(n, dtype=np.float64) + 1000.0 * (j + 1) for j, c in enumerate(COLUMNS)}
    return pd.DataFrame(data, index=index, columns=COLUMNS)


def run(src=None, matrix=None, keys=None, names=None):
    return apply_block(
        make_source() if src is None else src,
        MATRIX.copy() if matrix is None else matrix,
        copy.deepcopy(KEYS) if keys is None else keys,
        list(SPEC_FEATURES) if names is None else names,
    )


def snapshot(src, matrix, keys):
    return (bits(src.to_numpy()).copy(), src.index.copy(), list(src.columns),
            src.dtypes.tolist(), bits(matrix).copy(), copy.deepcopy(keys))


class AlignmentTests(unittest.TestCase):
    def test_aligns_by_key_date_first_index(self):
        new, rep = run()
        # source 列 1 = (D2,0050) → key 2；列 2 = (D1,2330) → key 1
        self.assertEqual(new["acc5"].tolist(), [0.25, 36.25, 18.25, 54.25])
        self.assertEqual(new.iloc[1, COLUMNS.index("bias5")], 42.25)    # 36 + 6
        self.assertEqual(new.iloc[2, COLUMNS.index("rsv240")], 35.25)   # 18 + 17
        self.assertEqual(new.loc[(pd.Timestamp(D2), "2330"), "rsv"], 66.25)  # 54 + 12
        self.assertFalse(rep["matrix_row_order_matched_source"])

    def test_aligns_by_key_stock_first_index(self):
        src = make_source(level_order=("stock_id", "date"))
        new, rep = run(src=src)
        self.assertEqual(list(new.index.names), ["stock_id", "date"])
        self.assertEqual(new.loc[("2330", pd.Timestamp(D2)), "bias240"], 65.25)  # 54 + 11
        self.assertEqual(new.loc[("0050", pd.Timestamp(D2)), "acc5"], 36.25)
        self.assertEqual(new.loc[("2330", pd.Timestamp(D1)), "acc10"], 19.25)
        self.assertEqual(rep["index_level_order"], ["stock_id", "date"])

    def test_identity_order_and_date_bounds(self):
        rows = [("1677-09-22", "0050"), ("2262-04-11", "0050")]
        keys = [[d, s] for d, s in rows]
        m = np.array([[1.5] * 18, [-2.5] * 18])
        new, rep = run(src=make_source(rows), matrix=m, keys=keys)
        self.assertEqual(new["rsv120"].tolist(), [1.5, -2.5])
        self.assertTrue(rep["matrix_row_order_matched_source"])

    def test_leading_zero_stock_id(self):
        new, _ = run()
        self.assertEqual(new.index.get_level_values("stock_id").tolist(),
                         ["0050", "0050", "2330", "2330"])
        keys = copy.deepcopy(KEYS)
        keys[0][1] = "50"
        with self.assertRaisesRegex(OverlayError, "鍵集合"):
            run(keys=keys)

    def test_columns_index_and_untouched_bits(self):
        src = make_source()
        src["close"] = f64([0x0, 0x8000000000000000, 0x7FF8000000000001, 0xFFF800000000DEAD])
        src["volume"] = np.array([np.inf, -np.inf, 1e-310, np.nan])
        new, rep = run(src=src)
        self.assertEqual(list(new.columns), COLUMNS)
        self.assertTrue(new.index.equals(src.index))
        self.assertTrue(all(dt == np.float64 for dt in new.dtypes))
        for c in ("close", "volume"):
            np.testing.assert_array_equal(bits(new[c]), bits(src[c]))
        self.assertTrue(rep["untouched_columns_bit_identical"])

    def test_inputs_unchanged_noncontiguous_matrix(self):
        src = make_source()
        big = np.full((4, 36), -1.0)
        big[:, 1::2] = MATRIX
        m = big[:, 1::2]
        self.assertFalse(m.flags.c_contiguous)
        keys = copy.deepcopy(KEYS)
        before = snapshot(src, m, keys)
        new, _ = apply_block(src, m, keys, list(SPEC_FEATURES))
        after = snapshot(src, m, keys)
        np.testing.assert_array_equal(before[0], after[0])
        self.assertTrue(before[1].equals(after[1]))
        self.assertEqual(before[2:4], after[2:4])
        np.testing.assert_array_equal(before[4], after[4])
        self.assertEqual(before[5], after[5])
        self.assertEqual(new["acc5"].tolist(), [0.25, 36.25, 18.25, 54.25])
        new.iloc[0, 0] = -999.0
        self.assertEqual(src.iloc[0, 0], 1000.0)
        new_f, _ = run(matrix=np.asfortranarray(MATRIX))
        self.assertEqual(new_f["rsv240"].tolist(), [17.25, 53.25, 35.25, 71.25])


class ReportTests(unittest.TestCase):
    def test_report_shape_and_json(self):
        _, rep = run()
        self.assertEqual(rep["schema"], "price-feature-overlay/1")
        self.assertEqual(rep["status"], "partial_rebuild_overlay")
        self.assertEqual((rep["rows"], rep["total_feature_count"],
                          rep["replaced_feature_count"], rep["cached_feature_count"]), (4, 20, 18, 2))
        self.assertEqual(rep["feature_names"], SPEC_FEATURES)
        self.assertIs(rep["point_in_time_verified"], False)
        self.assertIs(rep["full_feature_rebuild"], False)
        self.assertIs(rep["row_order_preserved"], True)
        self.assertEqual(json.loads(json.dumps(rep, allow_nan=False)), rep)

    def test_comparison_counts(self):
        rows = [(D1, f"{i:04d}") for i in range(8)]
        src = make_source(rows)
        one, three_half, two = 0x3FF0000000000000, 0x400C000000000000, 0x4000000000000000
        pz, nz, nan, nan_b = 0x0, 0x8000000000000000, 0x7FF8000000000000, 0x7FF8000000000123
        pinf, ninf = 0x7FF0000000000000, 0xFFF0000000000000
        # 列：相同 / 數值差 2.5 / +0 vs -0 / 相同NaN / NaN payload不同 / NaN vs 2 / inf vs -inf / 相同inf
        old = f64([one, one, pz, nan, nan, nan, pinf, pinf])
        new = f64([one, three_half, nz, nan, nan_b, two, ninf, pinf])
        src["acc5"] = old
        aligned = np.column_stack([src[f].to_numpy() for f in SPEC_FEATURES])
        aligned[:, 0] = new
        keys = [[d, s] for d, s in reversed(rows)]
        out, rep = apply_block(src, aligned[::-1].copy(), keys, list(SPEC_FEATURES))
        np.testing.assert_array_equal(bits(out["acc5"]), bits(new))
        self.assertEqual(rep["feature_comparisons"]["acc5"], {
            "joint_finite_count": 3,
            "finite_numeric_differences": 1,
            "finite_bit_differences": 2,
            "nan_mask_differences": 1,
            "positive_inf_mask_differences": 1,
            "negative_inf_mask_differences": 1,
            "nan_encoding_differences": 1,
            "max_abs_difference": 2.5,
            "overflow_count": 0,
        })
        other = rep["feature_comparisons"]["rsv240"]
        self.assertEqual((other["joint_finite_count"], other["finite_bit_differences"],
                          other["max_abs_difference"]), (8, 0, 0.0))
        json.dumps(rep, allow_nan=False)

    def test_overflow_and_no_finite(self):
        rows = [(D1, "0050"), (D1, "2330")]
        src = make_source(rows)
        src["acc5"] = np.array([1.7e308, 1.0])
        src["acc10"] = np.array([np.nan, np.inf])
        aligned = np.column_stack([src[f].to_numpy() for f in SPEC_FEATURES])
        aligned[:, 0] = [-1.7e308, 1.0]
        _, rep = apply_block(src, aligned, [[d, s] for d, s in rows], list(SPEC_FEATURES))
        a5, a10 = rep["feature_comparisons"]["acc5"], rep["feature_comparisons"]["acc10"]
        self.assertEqual((a5["joint_finite_count"], a5["finite_numeric_differences"],
                          a5["max_abs_difference"], a5["overflow_count"]), (2, 1, None, 1))
        self.assertEqual((a10["joint_finite_count"], a10["max_abs_difference"],
                          a10["overflow_count"], a10["nan_mask_differences"]), (0, None, 0, 0))
        text = json.dumps(rep, allow_nan=False)
        self.assertNotIn("Infinity", text)


class RejectionTests(unittest.TestCase):
    def test_bad_key_items_and_dates(self):
        bad_items = [
            ("tuple", (D1, "0050")), ("three", [D1, "0050", "x"]), ("swapped", ["0050", D1]),
            ("no_pad", ["2024-1-02", "0050"]), ("feb30", ["2024-02-30", "0050"]),
            ("slash", ["2024/01/02", "0050"]), ("compact", ["20240102", "0050"]),
            ("fullwidth", ["２０２４-01-02", "0050"]), ("newline", [D1 + "\n", "0050"]),
            ("ns_low", ["1677-09-21", "0050"]), ("ns_high", ["2262-04-12", "0050"]),
            ("ts", [pd.Timestamp(D1), "0050"]), ("int_sid", [D1, 50]), ("empty_sid", [D1, ""]),
        ]
        for label, item in bad_items:
            with self.subTest(label):
                keys = copy.deepcopy(KEYS)
                keys[0] = item
                with self.assertRaisesRegex(OverlayError, "row_keys"):
                    run(keys=keys)
        with self.assertRaisesRegex(OverlayError, "row_keys"):
            run(keys=tuple(copy.deepcopy(KEYS)))

    def test_key_set_mismatch_and_inputs_unchanged(self):
        dup = copy.deepcopy(KEYS)
        dup[3] = [D1, "0050"]
        with self.assertRaisesRegex(OverlayError, "重複"):
            run(keys=dup)
        with self.assertRaisesRegex(OverlayError, "鍵集合"):
            run(matrix=MATRIX[:3].copy(), keys=copy.deepcopy(KEYS[:3]))
        src = make_source()
        keys = copy.deepcopy(KEYS)
        keys[2] = ["2024-01-04", "0050"]
        m = MATRIX.copy()
        before = snapshot(src, m, keys)
        with self.assertRaisesRegex(OverlayError, "鍵集合"):
            apply_block(src, m, keys, list(SPEC_FEATURES))
        after = snapshot(src, m, keys)
        np.testing.assert_array_equal(before[0], after[0])
        np.testing.assert_array_equal(before[4], after[4])
        self.assertEqual(before[5], after[5])

    def test_bad_index(self):
        wrong_names = make_source()
        wrong_names.index = wrong_names.index.set_names(["day", "stock_id"])
        single = make_source()
        single.index = pd.DatetimeIndex(["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"],
                                        name="date")
        cases = {
            "duplicate": make_source([(D1, "0050"), (D1, "0050"), (D1, "2330"), (D2, "2330")]),
            "names": wrong_names,
            "single": single,
            "tz": make_source(tz="Asia/Taipei"),
            "not_midnight": make_source([("2024-01-02 09:30", "0050"), *ROWS[1:]]),
            "nat": make_source([(None, "0050"), *ROWS[1:]]),
            "int_sid": make_source([(D1, 50), *ROWS[1:]]),
            "empty_sid": make_source([(D1, ""), *ROWS[1:]]),
        }
        for label, src in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(OverlayError, "source.index"):
                    run(src=src)
        with self.assertRaisesRegex(OverlayError, "source.index"):
            run(src=make_source().iloc[:0], matrix=np.empty((0, 18)), keys=[])

    def test_bad_columns_and_dtypes(self):
        def with_close(dtype):
            s = make_source()
            s["close"] = s["close"].astype(dtype)
            return s
        src = make_source()
        cases = {
            "float32": with_close(np.float32),
            "object": with_close(object),
            "nullable": with_close("Float64"),
            "duplicate": pd.concat([src, src[["close"]]], axis=1),
            "int_name": src.rename(columns={"close": 0}),
            "empty_name": src.rename(columns={"close": ""}),
            "missing_feature": src.drop(columns=["rsv60"]),
        }
        for label, s in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(OverlayError, "source.columns"):
                    run(src=s)
        with self.assertRaises(OverlayError):
            run(src=[[1.0]])

    def test_bad_feature_names_and_matrix(self):
        swapped = list(SPEC_FEATURES)
        swapped[0], swapped[1] = swapped[1], swapped[0]
        for label, names in {"swapped": swapped, "tuple": tuple(SPEC_FEATURES),
                             "short": SPEC_FEATURES[:-1], "extra": SPEC_FEATURES + ["close"]}.items():
            with self.subTest(label):
                with self.assertRaisesRegex(OverlayError, "feature_names"):
                    run(names=names)
        for label, m in {
            "float32": MATRIX.astype(np.float32), "int64": MATRIX.astype(np.int64),
            "big_endian": MATRIX.astype(">f8"), "cols17": MATRIX[:, :17].copy(),
            "rows3": MATRIX[:3].copy(), "1d": MATRIX.ravel(), "list": MATRIX.tolist(),
            "np_matrix": np.asmatrix(MATRIX),
        }.items():
            with self.subTest(label):
                with self.assertRaisesRegex(OverlayError, "matrix"):
                    run(matrix=m)


if __name__ == "__main__":
    unittest.main()
