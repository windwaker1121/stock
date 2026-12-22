import unittest

import numpy as np
import pandas as pd

import delaysell as d


class DelaySellTest(unittest.TestCase):
    def test_label_filter_train(self):
        dates = pd.bdate_range("2015-12-20", periods=6)
        opens = pd.DataFrame(np.arange(1, 13, dtype=float).reshape(6, 2),
                             index=dates, columns=["1101", "2330"])
        idx = pd.MultiIndex.from_product([["1101", "2330"], dates],
                                         names=["stock_id", "date"])
        df = pd.DataFrame({"a": np.arange(12, dtype=float)}, index=idx)
        out = d._label(df, opens, None)
        self.assertEqual(list(out.columns), ["a", "rank", "return"])
        self.assertTrue(out.index.equals(df.index))  # 不重排
        self.assertEqual(len(d._filter(out, ["a"])), 10)  # 嚴格界外被移除
        self.assertLessEqual(d._train(out.dropna()).index.max(),
                             pd.Timestamp("2015-12-31"))

    def test_ratio_positive_negative(self):
        r = d._ratio(np.array([-1.0, 0.0, 1.0]))
        self.assertEqual(r.dtype, np.float64)
        self.assertEqual(r[1], 0.0)
        e = np.exp(1.0)
        want = (e - 1 / e) / (e + 1 / e)
        self.assertAlmostEqual(r[2], want, places=12)
        self.assertAlmostEqual(r[0], -want, places=12)

    def test_ratio_overflow_nan(self):
        r = d._ratio(np.array([0.0, 1000.0, -1000.0]))
        self.assertEqual(r[0], 0.0)
        self.assertTrue(np.isnan(r[1]) and np.isnan(r[2]))

    def test_clean_no_nan(self):
        out = d._clean({"a": float("nan"), "b": np.float64(1.5),
                        "c": [np.inf]})
        self.assertEqual(out, {"a": None, "b": 1.5, "c": [None]})


if __name__ == "__main__":
    unittest.main()
