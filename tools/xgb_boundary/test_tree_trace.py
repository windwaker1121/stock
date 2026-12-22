"""tree_trace 的 unittest（合成 fixture；不使用 xgboost、不訓練）。

注意：依派工要求，本檔撰寫時未執行。
"""

import copy
import json
import math
import unittest

import numpy as np

from tree_trace import trace

F32 = np.float32
MAX32 = float(np.finfo(np.float32).max)
DMIN = float(np.nextafter(F32(0.0), F32(np.inf)))  # 最小正 subnormal float32


def f32(x):
    return float(F32(x))


def down(x):
    return float(np.nextafter(F32(x), F32(-np.inf)))


def up(x):
    return float(np.nextafter(F32(x), F32(np.inf)))


def LEAF(v=0.0):
    return (-1, -1, 0, 0, v)


def STUMP(f=0, thr=0.5, dl=0):
    return [(1, 2, dl, f, thr), LEAF(-1.0), LEAF(1.0)]


# ---------------------------------------------------------------- fixtures
def make_tree(tid, nodes, nfeat):
    n = len(nodes)
    lc = [nd[0] for nd in nodes]
    rc = [nd[1] for nd in nodes]
    parents = [2147483647] * n
    for k in range(n):
        for c in (lc[k], rc[k]):
            if 0 <= c < n:
                parents[c] = k
    return {
        "base_weights": [0.0] * n,
        "categories": [], "categories_nodes": [],
        "categories_segments": [], "categories_sizes": [],
        "default_left": [nd[2] for nd in nodes],
        "id": tid,
        "left_children": lc,
        "loss_changes": [0.0] * n,
        "parents": parents,
        "right_children": rc,
        "split_conditions": [nd[4] for nd in nodes],
        "split_indices": [nd[3] for nd in nodes],
        "split_type": [0] * n,
        "sum_hessian": [1.0] * n,
        "tree_param": {"num_deleted": "0", "num_feature": str(nfeat),
                       "num_nodes": str(n), "size_leaf_vector": "0"},
    }


def make_model(trees_nodes, nfeat):
    trees = [make_tree(i, nodes, nfeat) for i, nodes in enumerate(trees_nodes)]
    return {
        "learner": {
            "attributes": {}, "feature_names": [], "feature_types": [],
            "gradient_booster": {
                "model": {
                    "gbtree_model_param": {"num_parallel_tree": "1",
                                           "num_trees": str(len(trees)),
                                           "size_leaf_vector": "0"},
                    "iteration_indptr": list(range(len(trees) + 1)),
                    "tree_info": [0] * len(trees),
                    "trees": trees,
                },
                "name": "gbtree",
            },
            "learner_model_param": {"base_score": "5E-1", "boost_from_average": "1",
                                    "num_class": "0", "num_feature": str(nfeat),
                                    "num_target": "1"},
            "objective": {"name": "reg:squarederror", "reg_loss_param": {"scaled_l2": "0"}},
        },
        "version": [2, 1, 4],
    }


# 兩層手算樹：node0 f0<0.5 (NaN 走左) → node1 f1<2.0 (NaN 走右)；node2/3/4 為葉
COUNT_NODES = [
    (1, 2, 1, 0, 0.5),
    (3, 4, 0, 1, 2.0),
    LEAF(0.1), LEAF(0.2), LEAF(0.3),
]
# node id 非 BFS 排列的樹
PERMUTED_NODES = [
    (3, 1, 0, 1, -0.25),
    LEAF(0.4), LEAF(0.5),
    (2, 4, 1, 0, 0.75),
    LEAF(0.6),
]


def trees_of(model):
    return model["learner"]["gradient_booster"]["model"]["trees"]


# ---------------------------------------------------------------- 獨立 scalar 參考
def scalar_walk(model, X):
    """逐列逐節點的 Python scalar walker，並收集所有事件（僅供小型測試）。"""
    trees = trees_of(model)
    nfeat = int(model["learner"]["learner_model_param"]["num_feature"])
    per = [dict(fl=0, fr=0, ml=0, mr=0, no=0, ulp=0, mind=None) for _ in range(nfeat)]
    leaves = np.zeros((len(X), len(trees)), dtype=np.int32)
    events = []
    for r in range(len(X)):
        for t, tr in enumerate(trees):
            k = 0
            while tr["left_children"][k] != -1:
                f = tr["split_indices"][k]
                v = float(F32(X[r][f]))
                th = float(F32(tr["split_conditions"][k]))
                p = per[f]
                if math.isnan(v):
                    go_left = tr["default_left"][k] == 1
                    p["ml" if go_left else "mr"] += 1
                else:
                    go_left = v < th
                    p["fl" if go_left else "fr"] += 1
                    opp = th if go_left else down(th)
                    step = up(v) if go_left else down(v)
                    if math.isfinite(step) and (step < th) != go_left:
                        p["ulp"] += 1
                    if math.isfinite(opp):
                        d = abs(opp - v)
                        events.append((d, r, t, k, f, v, th, "left" if go_left else "right", opp))
                        p["mind"] = d if p["mind"] is None else min(p["mind"], d)
                    else:
                        p["no"] += 1
                k = tr["left_children"][k] if go_left else tr["right_children"][k]
            leaves[r, t] = k
    events.sort(key=lambda e: e[:4])
    return leaves, per, events


def as_examples(events):
    keys = ("distance", "row", "tree", "node", "feature", "value", "threshold",
            "branch", "opposite_float32_value")
    return [dict(zip(keys, e)) for e in events]


def strip(ex):
    keys = ("distance", "row", "tree", "node", "feature", "value", "threshold",
            "branch", "opposite_float32_value")
    return [{k: e[k] for k in keys} for e in ex]


def dumps(report):
    return json.dumps(report, allow_nan=False, sort_keys=True)


# ---------------------------------------------------------------- 決策語意
class DecisionTests(unittest.TestCase):
    def test_strict_less_equal_and_adjacent(self):
        model = make_model([STUMP(thr=0.5)], 1)
        X = np.array([[0.25], [down(0.5)], [0.5], [up(0.5)]], dtype=np.float32)
        leaves, rep = trace(model, X)
        self.assertEqual(leaves.dtype, np.int32)
        self.assertEqual(leaves[:, 0].tolist(), [1, 1, 2, 2])
        u = 2.0 ** -25  # 0.5 下方 float32 間距
        self.assertEqual(rep["one_ulp_crossing_count"], 2)  # down(0.5) 與 0.5
        got = [(e["row"], e["distance"]) for e in rep["nearest"]]
        self.assertEqual(got, [(1, u), (2, u), (3, 3 * u), (0, 0.25)])
        eq = rep["nearest"][1]
        self.assertEqual(eq["branch"], "right")
        self.assertEqual(eq["opposite_float32_value"], 0.5 - u)
        self.assertGreater(eq["distance"], 0.0)  # 等值不是零改動翻轉

    def test_signed_zero(self):
        model = make_model([STUMP(thr=0.0), STUMP(thr=-0.0)], 1)
        X = np.array([[-0.0], [0.0], [-DMIN], [DMIN]], dtype=np.float32)
        leaves, rep = trace(model, X)
        self.assertEqual(leaves.tolist(), [[2, 2], [2, 2], [1, 1], [2, 2]])
        # -0.0、+0.0（右→下一格為 -DMIN）與 -DMIN（左→上一格為 -0.0）會翻轉；+DMIN 不會
        self.assertEqual(rep["one_ulp_crossing_count"], 6)
        self.assertEqual(rep["features"][0]["min_distance"], DMIN)
        first = rep["nearest"][0]
        self.assertEqual((first["row"], first["tree"], first["node"]), (0, 0, 0))
        self.assertEqual(math.copysign(1.0, first["value"]), -1.0)
        self.assertEqual(first["opposite_float32_value"], -DMIN)
        far = [e for e in rep["nearest"] if e["row"] == 3]
        self.assertTrue(far and all(e["distance"] == 2 * DMIN for e in far))
        dumps(rep)

    def test_nan_default_paths_and_payloads(self):
        model = make_model([STUMP(thr=0.0, dl=1), STUMP(thr=0.0, dl=0)], 1)
        bits64 = np.array([0x7FF8000000000000, 0x7FF0000000000001,
                           0xFFF8000000000000, 0x7FF8DEAD00000000], dtype=np.uint64)
        X64 = bits64.view(np.float64).reshape(-1, 1)
        X32 = np.array([0x7FC00000, 0x7FC00001, 0xFFC00000], dtype=np.uint32).view(np.float32).reshape(-1, 1)
        for X in (X64, X32):
            leaves, rep = trace(model, X)
            self.assertEqual(leaves.tolist(), [[1, 2]] * len(X))
            f0 = rep["features"][0]
            self.assertEqual((f0["missing_default_left"], f0["missing_default_right"]), (len(X), len(X)))
            self.assertEqual(rep["finite_decisions"], 0)
            self.assertEqual(rep["nearest"], [])
            self.assertIsNone(f0["min_distance"])
            dumps(rep)

    def test_leaf_root_and_zero_rows(self):
        model = make_model([[LEAF(0.3)], STUMP(f=1, thr=1.0)], 2)
        X = np.array([[np.nan, 0.0], [5.0, 2.0]])
        leaves, rep = trace(model, X)
        self.assertEqual(leaves.tolist(), [[0, 1], [0, 2]])
        self.assertEqual(rep["total_decisions"], 2)
        for dt in (np.float32, np.float64):
            leaves, rep = trace(model, np.empty((0, 2), dtype=dt))
            self.assertEqual(leaves.shape, (0, 2))
            self.assertEqual(leaves.dtype, np.int32)
            self.assertEqual(rep["total_decisions"], 0)
            self.assertEqual(rep["nearest"], [])
            self.assertTrue(all(f["min_distance"] is None for f in rep["features"]))
            dumps(rep)

    def test_float64_quantization_same_float32(self):
        thr = f32(0.1)  # 0.10000000149011612
        model = make_model([STUMP(thr=thr)], 1)
        a = 0.1
        b = float(np.nextafter(0.1, 1.0))
        self.assertTrue(a < thr and b < thr)  # float64 比較會走左
        X = np.array([[a], [b]], dtype=np.float64)
        self.assertNotEqual(X[0].tobytes(), X[1].tobytes())
        leaves, rep = trace(model, X)
        self.assertEqual(leaves[:, 0].tolist(), [2, 2])  # float32 相等 → 右
        self.assertEqual({e["value"] for e in rep["nearest"]}, {thr})
        leaves32, rep32 = trace(model, X.astype(np.float32))
        np.testing.assert_array_equal(leaves, leaves32)
        self.assertEqual(rep["nearest"], rep32["nearest"])

    def test_extreme_finite_and_no_finite_opposite(self):
        model = make_model([STUMP(thr=MAX32), STUMP(thr=-MAX32)], 1)
        X = np.array([[MAX32], [down(MAX32)], [-MAX32], [0.0]], dtype=np.float32)
        leaves, rep = trace(model, X)
        self.assertEqual(leaves.tolist(), [[2, 2], [1, 2], [1, 2], [1, 2]])
        self.assertEqual(rep["no_finite_opposite_count"], 4)  # tree1 全部在右且對側只有 -inf
        self.assertEqual(rep["one_ulp_crossing_count"], 2)
        ulp = 2.0 ** 104
        got = [(e["row"], e["tree"], e["distance"]) for e in rep["nearest"]]
        self.assertEqual(got, [(0, 0, ulp), (1, 0, ulp), (3, 0, MAX32), (2, 0, 2 * MAX32)])
        dumps(rep)

    def test_only_no_finite_opposite(self):
        model = make_model([STUMP(thr=-MAX32)], 1)
        leaves, rep = trace(model, np.array([[-MAX32]]))
        self.assertEqual(leaves.tolist(), [[2]])
        self.assertEqual(rep["no_finite_opposite_count"], 1)
        self.assertEqual(rep["one_ulp_crossing_count"], 0)  # 下一格是 -inf，不算
        self.assertIsNone(rep["features"][0]["min_distance"])
        self.assertEqual(rep["nearest"], [])
        dumps(rep)


# ---------------------------------------------------------------- 計數與排序
class ReportTests(unittest.TestCase):
    def test_hand_counts(self):
        model = make_model([COUNT_NODES], 2)
        X = np.array([[0.0, 1.0], [1.0, np.nan], [np.nan, 3.0]])
        leaves, rep = trace(model, X)
        self.assertEqual(leaves.tolist(), [[3], [2], [4]])
        f0, f1 = rep["features"]
        self.assertEqual((f0["finite_left"], f0["finite_right"],
                          f0["missing_default_left"], f0["missing_default_right"]), (1, 1, 1, 0))
        self.assertEqual((f1["finite_left"], f1["finite_right"],
                          f1["missing_default_left"], f1["missing_default_right"]), (1, 1, 0, 0))
        self.assertEqual((rep["total_decisions"], rep["finite_decisions"], rep["missing_decisions"]), (5, 4, 1))
        self.assertEqual((f0["min_distance"], f1["min_distance"]), (0.5, 1.0))
        self.assertEqual(rep["one_ulp_crossing_count"], 0)
        self.assertEqual(rep["no_finite_opposite_count"], 0)
        expected = [
            dict(distance=0.5, row=0, tree=0, node=0, feature=0, value=0.0, threshold=0.5,
                 branch="left", opposite_float32_value=0.5),
            dict(distance=0.5 + 2.0 ** -25, row=1, tree=0, node=0, feature=0, value=1.0,
                 threshold=0.5, branch="right", opposite_float32_value=0.5 - 2.0 ** -25),
            dict(distance=1.0, row=0, tree=0, node=1, feature=1, value=1.0, threshold=2.0,
                 branch="left", opposite_float32_value=2.0),
            dict(distance=1.0 + 2.0 ** -23, row=2, tree=0, node=1, feature=1, value=3.0,
                 threshold=2.0, branch="right", opposite_float32_value=2.0 - 2.0 ** -23),
        ]
        self.assertEqual(rep["nearest"], expected)
        self.assertEqual(rep["nrows"], 3)
        self.assertEqual(rep["ntrees"], 1)
        dumps(rep)

    def test_ties_and_max_examples(self):
        model = make_model([STUMP(thr=1.0), STUMP(thr=1.0)], 1)
        X = np.array([[0.5], [0.5], [0.5], [0.75]])
        keys = lambda rep: [(e["row"], e["tree"]) for e in rep["nearest"]]  # noqa: E731
        _, r3 = trace(model, X, max_examples=3)
        self.assertEqual(keys(r3), [(3, 0), (3, 1), (0, 0)])
        _, r5 = trace(model, X, max_examples=5)
        self.assertEqual(keys(r5), [(3, 0), (3, 1), (0, 0), (0, 1), (1, 0)])
        _, rall = trace(model, X, max_examples=100)
        self.assertEqual(len(rall["nearest"]), 8)
        self.assertEqual(rall["nearest"][:5], r5["nearest"])
        _, r0 = trace(model, X, max_examples=0)
        self.assertEqual(r0["nearest"], [])
        self.assertEqual(r0["features"], rall["features"])
        self.assertEqual(r0["features"][0]["min_distance"], 0.25)
        for bad in (-1, 101, True, 1.5, "3", None):
            with self.assertRaises(ValueError):
                trace(model, X, max_examples=bad)

    def test_random_against_scalar_walker_and_determinism(self):
        rng = np.random.default_rng(20261222)
        nfeat = 4
        trees = []
        for _ in range(6):
            nodes = []
            for k in range(15):
                if k < 7:
                    nodes.append((2 * k + 1, 2 * k + 2, int(rng.integers(0, 2)),
                                  int(rng.integers(0, nfeat)), f32(rng.normal())))
                else:
                    nodes.append(LEAF(f32(rng.normal())))
            trees.append(nodes)
        trees += [[LEAF(0.5)], STUMP(f=2, thr=0.0, dl=1), PERMUTED_NODES]
        model = make_model(trees, nfeat)
        X = rng.normal(size=(240, nfeat))
        X[rng.random(X.shape) < 0.1] = np.nan
        X[0, :] = 0.0
        X[1, :] = -0.0
        r = 2
        for tr in trees_of(model):
            for k, lc in enumerate(tr["left_children"]):
                if lc == -1:
                    continue
                f, th = tr["split_indices"][k], tr["split_conditions"][k]
                for v in (th, down(th), up(th)):
                    X[r % len(X), f] = v
                    r += 1
        model_before = copy.deepcopy(model)

        leaves, rep = trace(model, X, max_examples=25)
        ref_leaves, per, events = scalar_walk(model, X)
        np.testing.assert_array_equal(leaves, ref_leaves)
        for j, p in enumerate(per):
            f = rep["features"][j]
            self.assertEqual(
                (f["finite_left"], f["finite_right"], f["missing_default_left"],
                 f["missing_default_right"], f["no_finite_opposite"], f["one_ulp_crossing"],
                 f["min_distance"]),
                (p["fl"], p["fr"], p["ml"], p["mr"], p["no"], p["ulp"], p["mind"]))
        self.assertEqual(rep["total_decisions"],
                         sum(p["fl"] + p["fr"] + p["ml"] + p["mr"] for p in per))
        self.assertEqual(strip(rep["nearest"]), as_examples(events[:25]))

        leaves2, rep2 = trace(model, X, max_examples=25)
        np.testing.assert_array_equal(leaves, leaves2)
        self.assertEqual(dumps(rep), dumps(rep2))
        self.assertEqual(model, model_before)


# ---------------------------------------------------------------- 不變性與輸入驗證
class InputTests(unittest.TestCase):
    def setUp(self):
        self.model = make_model([COUNT_NODES], 2)

    def test_inputs_not_modified(self):
        X = np.array([[0.0, 1.0], [np.nan, -0.0], [0.5, 2.0]])
        X.flags.writeable = True
        raw, model_before = X.tobytes(), copy.deepcopy(self.model)
        trace(self.model, X)
        self.assertEqual(X.tobytes(), raw)
        self.assertEqual(X.dtype, np.float64)
        self.assertEqual(self.model, model_before)
        X32 = X.astype(np.float32)
        raw32 = X32.tobytes()
        trace(self.model, X32)
        self.assertEqual(X32.tobytes(), raw32)

    def test_inf_and_overflow_rejected(self):
        for X in (np.array([[np.inf, 0.0]]), np.array([[0.0, -np.inf]], dtype=np.float32),
                  np.array([[1e39, 0.0]]), np.array([[0.0, -3.5e38]])):
            with self.assertRaises(ValueError):
                trace(self.model, X)
        # 低於溢位中點的 float64 會捨入成 MAX32，屬有限值
        leaves, rep = trace(self.model, np.array([[MAX32 + 2.0 ** 100, 0.0]]))
        self.assertEqual(leaves.tolist(), [[2]])
        self.assertEqual(rep["nearest"][0]["value"], MAX32)

    def test_bad_matrix_types(self):
        good = np.zeros((2, 2))
        bads = [
            good.tolist(), good[0], good.reshape(1, 2, 2), good.astype(np.int64),
            good.astype(np.float16), good.astype(">f8"), good.astype(">f4"),
            np.zeros((2, 3)), np.asmatrix(good), good.astype(np.complex128), good.astype(object),
        ]
        for X in bads:
            with self.assertRaises(ValueError):
                trace(self.model, X)


class ModelValidationTests(unittest.TestCase):
    def assert_bad(self, mutate, nodes=None, nfeat=2):
        model = make_model([nodes or COUNT_NODES], nfeat)
        if mutate is not None:
            mutate(model)
        with self.assertRaises(ValueError):
            trace(model, np.zeros((1, nfeat)))

    def test_array_sizes_and_types(self):
        def t0(m):
            return trees_of(m)[0]
        muts = [
            lambda m: t0(m)["left_children"].append(-1),
            lambda m: t0(m)["split_conditions"].pop(),
            lambda m: t0(m).__setitem__("split_conditions", tuple(t0(m)["split_conditions"])),
            lambda m: t0(m).__setitem__("left_children", np.array(t0(m)["left_children"])),
            lambda m: t0(m).pop("default_left"),
            lambda m: t0(m).pop("split_type"),
            lambda m: t0(m)["left_children"].__setitem__(0, 1.0),
            lambda m: t0(m)["default_left"].__setitem__(0, True),
            lambda m: t0(m).__setitem__("default_left", [bool(v) for v in t0(m)["default_left"]]),
            lambda m: t0(m)["default_left"].__setitem__(0, 2),
            lambda m: t0(m)["split_indices"].__setitem__(0, 2),
            lambda m: t0(m)["split_indices"].__setitem__(0, -1),
            lambda m: t0(m)["split_indices"].__setitem__(0, True),
            lambda m: t0(m)["split_indices"].__setitem__(0, 0.0),
            lambda m: t0(m)["split_conditions"].__setitem__(0, "0.5"),
            lambda m: t0(m)["split_conditions"].__setitem__(0, True),
            lambda m: t0(m)["split_conditions"].__setitem__(0, None),
            lambda m: t0(m)["split_conditions"].__setitem__(0, float("nan")),
            lambda m: t0(m)["split_conditions"].__setitem__(0, float("inf")),
            lambda m: t0(m)["split_conditions"].__setitem__(0, 1e39),
            lambda m: t0(m)["split_conditions"].__setitem__(2, 10 ** 400),
            lambda m: t0(m).__setitem__("id", 1),
            lambda m: t0(m).__setitem__("id", True),
            lambda m: t0(m)["tree_param"].__setitem__("num_nodes", "6"),
            lambda m: t0(m)["tree_param"].__setitem__("num_feature", "3"),
            lambda m: trees_of(m).append(copy.deepcopy(t0(m))),
            lambda m: m["learner"]["gradient_booster"]["model"].__setitem__("trees", {}),
            lambda m: m["learner"].pop("objective"),
            lambda m: m.pop("learner"),
        ]
        for mut in muts:
            with self.subTest(mut=mut):
                self.assert_bad(mut)
        with self.assertRaises(ValueError):
            trace([], np.zeros((1, 2)))

    def test_int_param_strings(self):
        for bad in ("-2", "2.0", "", " 2", "+2", "２", True, 2, None):
            with self.subTest(bad=bad):
                self.assert_bad(lambda m, b=bad: m["learner"]["learner_model_param"]
                                .__setitem__("num_feature", b))
        self.assert_bad(lambda m: m["learner"]["gradient_booster"]["model"]
                        ["gbtree_model_param"].__setitem__("num_trees", "-1"))

    def test_graph_errors(self):
        L = LEAF()
        cases = {
            "half_leaf": [(1, -1, 0, 0, 0.5), L, L],
            "same_children": [(1, 1, 0, 0, 0.5), L, L],
            "out_of_range": [(1, 5, 0, 0, 0.5), L, L],
            "bad_leaf_marker": [(1, 2, 0, 0, 0.5), (-2, -2, 0, 0, 0.0), L],
            "root_as_child": [(1, 2, 0, 0, 0.5), (0, 3, 0, 0, 0.5), L, L],
            "self_loop": [(1, 2, 0, 0, 0.5), (1, 3, 0, 0, 0.5), L, L],
            "shared_child": [(1, 2, 0, 0, 0.5), (3, 2, 0, 0, 0.5), L, L],
            "unreachable": [(1, 2, 0, 0, 0.5), L, L, L],
            # node3 ↔ node4 形成不含 root 的 cycle，入度皆為 1
            "detached_cycle": [(1, 2, 0, 0, 0.5), L, L, (4, 5, 0, 0, 0.5), (3, 6, 0, 0, 0.5), L, L],
        }
        for name, nodes in cases.items():
            with self.subTest(case=name):
                self.assert_bad(None, nodes=nodes, nfeat=1)
        self.assert_bad(lambda m: trees_of(m).__setitem__(0, make_tree(0, [], 1)),
                        nodes=[L], nfeat=1)

    def test_unsupported_modes(self):
        lmp = lambda m: m["learner"]["learner_model_param"]  # noqa: E731
        gbm = lambda m: m["learner"]["gradient_booster"]["model"]  # noqa: E731
        tr = lambda m: trees_of(m)[0]  # noqa: E731
        muts = [
            lambda m: lmp(m).__setitem__("num_class", "3"),
            lambda m: lmp(m).__setitem__("num_target", "2"),
            lambda m: m["learner"]["objective"].__setitem__("name", "binary:logistic"),
            lambda m: m["learner"]["gradient_booster"].__setitem__("name", "dart"),
            lambda m: gbm(m)["gbtree_model_param"].__setitem__("num_parallel_tree", "2"),
            lambda m: gbm(m)["gbtree_model_param"].__setitem__("size_leaf_vector", "1"),
            lambda m: gbm(m).__setitem__("tree_info", [1]),
            lambda m: tr(m)["tree_param"].__setitem__("num_deleted", "1"),
            lambda m: tr(m)["tree_param"].__setitem__("size_leaf_vector", "1"),
            lambda m: tr(m)["split_type"].__setitem__(0, 1),
            lambda m: tr(m).__setitem__("categories", [1]),
            lambda m: tr(m).__setitem__("categories_nodes", [0]),
            lambda m: tr(m).__setitem__("categories_segments", [0]),
            lambda m: tr(m).__setitem__("categories_sizes", [1]),
        ]
        for mut in muts:
            with self.subTest(mut=mut):
                self.assert_bad(mut)

    def test_valid_fixture_passes(self):
        leaves, _ = trace(make_model([COUNT_NODES, PERMUTED_NODES], 2), np.zeros((1, 2)))
        # tree1: node0 f1=0 >= -0.25 → 右 node1
        self.assertEqual(leaves.tolist(), [[3, 1]])


if __name__ == "__main__":
    unittest.main()
