"""固定 XGBoost 數值 gbtree JSON 的樹邊界診斷器（純 NumPy / stdlib）。

只處理：單 target、reg:squarederror、gbtree、num_class=0、num_parallel_tree=1、
num_deleted=0、size_leaf_vector=0、所有 split_type=0、categories 相關 array 為空。
其餘模式一律 ValueError，不猜測。

走訪語意（對照 XGBoost v2.1.4 predict_fn.h GetDecision）：
  * 特徵值與門檻都先轉 float32；
  * NaN 走 default_left 指定的 child；
  * 否則 fvalue < threshold 走左，相等或大於走右（嚴格 <）。

本模組不訓練、不載入 pickle、不 import xgboost、無 I/O／CLI／網路。
它是診斷器，不取代官方推論；不模擬收益，也不代表任何可交易性。
"""

from __future__ import annotations

import re

import numpy as np

__all__ = ["trace", "SCHEMA", "MAX_EXAMPLES_CAP"]

SCHEMA = "xgb-gbtree-boundary-trace/v1"
MAX_EXAMPLES_CAP = 100

_UINT_RE = re.compile(r"[0-9]+")
_F32_NEG_INF = np.float32(-np.inf)
_F32_POS_INF = np.float32(np.inf)

_NOTES = [
    "leaves 每格為該棵樹原始 node index（JSON array 位置），不是葉序號。",
    "counterfactual（opposite_float32_value / distance）只存在於模型輸入空間，"
    "不保證可由真實行情或特徵計算流程產生。",
    "結果不證明未來資料、其他 CPU／GPU、其他 XGBoost 版本或重訓模型的等價性。",
    "本實作未載入官方 Booster；leaf 一致性需另以官方 pred_leaf 覆核。",
    "本報告不模擬收益，也不代表可交易。",
]


# ---------------------------------------------------------------- 模型驗證
def _dict(obj, where):
    if not isinstance(obj, dict):
        raise ValueError(f"{where} 必須是 dict")
    return obj


def _get(d, key, where):
    if key not in d:
        raise ValueError(f"缺少 {where}.{key}")
    return d[key]


def _param_uint(d, key, where):
    """XGBoost 參數以十進位非負整數字串儲存；拒絕負號、小數、bool、空白。"""
    v = _get(d, key, where)
    if type(v) is not str or not _UINT_RE.fullmatch(v):
        raise ValueError(f"{where}.{key} 必須是非負十進位整數字串，收到 {v!r}")
    return int(v)


def _list(tree, key, n, where):
    arr = _get(tree, key, where)
    if type(arr) is not list:
        raise ValueError(f"{where}.{key} 必須是 list")
    if len(arr) != n:
        raise ValueError(f"{where}.{key} 長度 {len(arr)} != num_nodes {n}")
    return arr


def _int_list(tree, key, n, where):
    arr = _list(tree, key, n, where)
    for v in arr:
        if type(v) is not int:  # 排除 bool / float / str / numpy 型別
            raise ValueError(f"{where}.{key} 只接受 int，收到 {v!r}")
    return arr


class _Tree:
    __slots__ = ("is_leaf", "left", "right", "default_left", "feat", "thr")


def _parse_tree(tree, i, nfeat):
    where = f"trees[{i}]"
    tree = _dict(tree, where)
    tid = _get(tree, "id", where)
    if type(tid) is not int or tid != i:
        raise ValueError(f"{where}.id 必須是連續 int {i}，收到 {tid!r}")
    tp = _dict(_get(tree, "tree_param", where), f"{where}.tree_param")
    if _param_uint(tp, "num_deleted", where) != 0:
        raise ValueError(f"{where}: 不支援 num_deleted != 0")
    if _param_uint(tp, "size_leaf_vector", where) != 0:
        raise ValueError(f"{where}: 不支援 size_leaf_vector != 0（多 target 葉）")
    if _param_uint(tp, "num_feature", where) != nfeat:
        raise ValueError(f"{where}.tree_param.num_feature 與 learner 不符")
    n = _param_uint(tp, "num_nodes", where)
    if n < 1:
        raise ValueError(f"{where}: num_nodes 必須 >= 1")

    for key in ("categories", "categories_nodes", "categories_segments", "categories_sizes"):
        if key in tree and tree[key] != []:
            raise ValueError(f"{where}.{key} 非空：不支援類別分裂")

    lc = _int_list(tree, "left_children", n, where)
    rc = _int_list(tree, "right_children", n, where)
    dl = _int_list(tree, "default_left", n, where)
    si = _int_list(tree, "split_indices", n, where)
    st = _int_list(tree, "split_type", n, where)
    conds = _list(tree, "split_conditions", n, where)
    for v in conds:
        if type(v) not in (int, float):
            raise ValueError(f"{where}.split_conditions 只接受數字，收到 {v!r}")
    try:
        c64 = np.array(conds, dtype=np.float64)
    except OverflowError:
        raise ValueError(f"{where}.split_conditions 超出 float 範圍") from None
    with np.errstate(over="ignore", invalid="ignore"):
        c32 = c64.astype(np.float32)
    if not (np.isfinite(c64).all() and np.isfinite(c32).all()):
        raise ValueError(f"{where}.split_conditions 必須可表示為有限 float32")

    indeg = [0] * n
    feat = [0] * n
    for k in range(n):
        if st[k] != 0:
            raise ValueError(f"{where}: node {k} split_type={st[k]}，不支援類別分裂")
        if dl[k] not in (0, 1):
            raise ValueError(f"{where}: node {k} default_left 必須是 0/1")
        l, r = lc[k], rc[k]
        if l == -1 and r == -1:
            continue  # 葉；split_conditions[k] 為葉值，保留不累加
        if l == -1 or r == -1:
            raise ValueError(f"{where}: node {k} 只有一個 child")
        if not (0 <= l < n and 0 <= r < n):
            raise ValueError(f"{where}: node {k} child 索引超出範圍")
        if l == r:
            raise ValueError(f"{where}: node {k} 左右 child 相同")
        if l == 0 or r == 0:
            raise ValueError(f"{where}: node {k} 指回 root 0（cycle）")
        if not (0 <= si[k] < nfeat):
            raise ValueError(f"{where}: node {k} split_indices={si[k]} 超出 0..{nfeat - 1}")
        feat[k] = si[k]
        indeg[l] += 1
        indeg[r] += 1
    for k in range(1, n):
        if indeg[k] > 1:
            raise ValueError(f"{where}: node {k} 被多個 parent 共用（shared child / cycle）")
        if indeg[k] == 0:
            raise ValueError(f"{where}: node {k} 孤立（無 parent）")

    seen = [False] * n
    seen[0] = True
    stack = [0]
    count = 1
    while stack:
        k = stack.pop()
        if lc[k] == -1:
            continue
        for c in (lc[k], rc[k]):
            if seen[c]:
                raise ValueError(f"{where}: node {c} 重複到達（cycle）")
            seen[c] = True
            count += 1
            stack.append(c)
    if count != n:
        raise ValueError(f"{where}: 有從 root 不可達的 node（不含 root 的 cycle 或孤立子樹）")

    t = _Tree()
    t.left = np.array(lc, dtype=np.int32)
    t.right = np.array(rc, dtype=np.int32)
    t.is_leaf = t.left == -1
    t.default_left = np.array(dl, dtype=np.int8) == 1
    t.feat = np.array(feat, dtype=np.intp)
    t.thr = c32
    return t


def _parse_model(model):
    model = _dict(model, "model")
    learner = _dict(_get(model, "learner", "model"), "learner")
    lmp = _dict(_get(learner, "learner_model_param", "learner"), "learner_model_param")
    nfeat = _param_uint(lmp, "num_feature", "learner_model_param")
    if _param_uint(lmp, "num_class", "learner_model_param") != 0:
        raise ValueError("不支援 num_class != 0")
    if _param_uint(lmp, "num_target", "learner_model_param") != 1:
        raise ValueError("不支援 num_target != 1")
    obj = _dict(_get(learner, "objective", "learner"), "objective")
    if obj.get("name") != "reg:squarederror":
        raise ValueError(f"不支援 objective {obj.get('name')!r}")
    gb = _dict(_get(learner, "gradient_booster", "learner"), "gradient_booster")
    if gb.get("name") != "gbtree":
        raise ValueError(f"不支援 booster {gb.get('name')!r}")
    gm = _dict(_get(gb, "model", "gradient_booster"), "gradient_booster.model")
    gmp = _dict(_get(gm, "gbtree_model_param", "gbtree"), "gbtree_model_param")
    if _param_uint(gmp, "num_parallel_tree", "gbtree_model_param") != 1:
        raise ValueError("不支援 num_parallel_tree != 1")
    if _param_uint(gmp, "size_leaf_vector", "gbtree_model_param") != 0:
        raise ValueError("不支援 size_leaf_vector != 0")
    ntrees = _param_uint(gmp, "num_trees", "gbtree_model_param")
    trees = _get(gm, "trees", "gbtree")
    if type(trees) is not list or len(trees) != ntrees:
        raise ValueError("trees 必須是長度等於 num_trees 的 list")
    if "tree_info" in gm:
        ti = gm["tree_info"]
        if type(ti) is not list or len(ti) != ntrees or any(type(v) is not int or v != 0 for v in ti):
            raise ValueError("tree_info 必須是長度 num_trees、全為 int 0 的 list")
    return nfeat, [_parse_tree(t, i, nfeat) for i, t in enumerate(trees)]


# ---------------------------------------------------------------- 輸入矩陣
def _as_float32(matrix, nfeat):
    if type(matrix) is not np.ndarray:
        raise ValueError("matrix 必須是 numpy.ndarray（不接受 list 或子類別）")
    if matrix.ndim != 2:
        raise ValueError("matrix 必須是 2D")
    if matrix.dtype.type not in (np.float32, np.float64) or not matrix.dtype.isnative:
        raise ValueError(f"matrix dtype 必須是 native float32/float64，收到 {matrix.dtype}")
    if matrix.shape[1] != nfeat:
        raise ValueError(f"matrix 欄數 {matrix.shape[1]} != num_feature {nfeat}")
    if np.isinf(matrix).any():
        raise ValueError("matrix 含 Inf")
    with np.errstate(over="ignore", invalid="ignore"):
        x32 = np.array(matrix, dtype=np.float32, order="C", copy=True)
    if np.isinf(x32).any():
        raise ValueError("matrix 轉 float32 溢位為 Inf")
    return x32


# ---------------------------------------------------------------- 統計累積
_TOP_KEYS = ("dist", "row", "tree", "node", "feat", "val", "thr", "left", "opp")


class _Stats:
    def __init__(self, nfeat, k):
        self.nfeat = nfeat
        self.k = k
        z = lambda: np.zeros(nfeat, dtype=np.int64)  # noqa: E731
        self.finite_left, self.finite_right = z(), z()
        self.missing_left, self.missing_right = z(), z()
        self.no_opp, self.one_ulp = z(), z()
        self.min_dist = np.full(nfeat, np.inf)
        self.top = None

    def _bc(self, idx):
        return np.bincount(idx, minlength=self.nfeat)

    def add(self, tree, rows, nodes, feat, vals, thr, missing, left, go_left):
        mf, mg = feat[missing], go_left[missing]
        self.missing_left += self._bc(mf[mg])
        self.missing_right += self._bc(mf[~mg])

        fin = ~missing
        f, v, th, lf = feat[fin], vals[fin], thr[fin], left[fin]
        if f.size == 0:
            return
        self.finite_left += self._bc(f[lf])
        self.finite_right += self._bc(f[~lf])
        with np.errstate(over="ignore", invalid="ignore"):
            opp = np.where(lf, th, np.nextafter(th, _F32_NEG_INF))
            step = np.where(lf, np.nextafter(v, _F32_POS_INF), np.nextafter(v, _F32_NEG_INF))
        cross = np.isfinite(step) & ((step < th) != lf)
        self.one_ulp += self._bc(f[cross])
        has = np.isfinite(opp)
        self.no_opp += self._bc(f[~has])
        if not has.any():
            return
        r, nd = rows[fin][has], nodes[fin][has]
        f, v, th, lf, opp = f[has], v[has], th[has], lf[has], opp[has]
        dist = np.abs(opp.astype(np.float64) - v.astype(np.float64))
        np.minimum.at(self.min_dist, f, dist)
        if self.k:
            batch = dict(dist=dist, row=r.astype(np.int64), tree=np.full(r.size, tree, np.int64),
                         node=nd.astype(np.int64), feat=f.astype(np.int64), val=v, thr=th,
                         left=lf, opp=opp)
            self._merge(batch)

    def _merge(self, b):
        k = self.k
        if self.top is not None and self.top["dist"].size == k:
            m = b["dist"] <= self.top["dist"][-1]
            b = {key: a[m] for key, a in b.items()}
        if b["dist"].size > k:
            kth = np.partition(b["dist"], k - 1)[k - 1]
            m = b["dist"] <= kth  # 保留同距離 tie，交由 lexsort 決定
            b = {key: a[m] for key, a in b.items()}
        if b["dist"].size == 0:
            return
        if self.top is not None:
            b = {key: np.concatenate((self.top[key], b[key])) for key in _TOP_KEYS}
        order = np.lexsort((b["node"], b["tree"], b["row"], b["dist"]))[:k]
        self.top = {key: a[order] for key, a in b.items()}

    def examples(self):
        if self.top is None:
            return []
        t = self.top
        return [
            {
                "row": int(t["row"][i]), "tree": int(t["tree"][i]), "node": int(t["node"][i]),
                "feature": int(t["feat"][i]),
                "value": float(t["val"][i]), "threshold": float(t["thr"][i]),
                "branch": "left" if t["left"][i] else "right",
                "opposite_float32_value": float(t["opp"][i]),
                "distance": float(t["dist"][i]),
            }
            for i in range(t["dist"].size)
        ]


# ---------------------------------------------------------------- 公開 API
def trace(model: dict, matrix: np.ndarray, max_examples: int = 16):
    """走訪每棵樹，回傳 (leaves, report)。

    leaves: int32，shape (nrows, ntrees)，每格是原始 node index。
    report: 可 json.dumps(allow_nan=False) 的 dict。
    不修改 model 或 matrix。
    """
    if type(max_examples) is not int or not 0 <= max_examples <= MAX_EXAMPLES_CAP:
        raise ValueError(f"max_examples 必須是 0..{MAX_EXAMPLES_CAP} 的 int")
    nfeat, trees = _parse_model(model)
    x = _as_float32(matrix, nfeat)
    nrows, ntrees = x.shape[0], len(trees)
    leaves = np.empty((nrows, ntrees), dtype=np.int32)
    st = _Stats(nfeat, max_examples)
    all_rows = np.arange(nrows, dtype=np.intp)

    for t, tr in enumerate(trees):
        rows = all_rows
        nodes = np.zeros(nrows, dtype=np.int32)
        while rows.size:  # 每輪處理一層；已驗證無 cycle，必終止
            at_leaf = tr.is_leaf[nodes]
            if at_leaf.any():
                leaves[rows[at_leaf], t] = nodes[at_leaf]
                keep = ~at_leaf
                rows, nodes = rows[keep], nodes[keep]
                if not rows.size:
                    break
            feat = tr.feat[nodes]
            thr = tr.thr[nodes]
            vals = x[rows, feat]
            missing = np.isnan(vals)
            left = vals < thr  # NaN 比較為 False，之後由 missing 覆蓋
            go_left = np.where(missing, tr.default_left[nodes], left)
            st.add(t, rows, nodes, feat, vals, thr, missing, left, go_left)
            nodes = np.where(go_left, tr.left[nodes], tr.right[nodes])

    features = []
    for j in range(nfeat):
        md = st.min_dist[j]
        features.append({
            "feature": j,
            "finite_left": int(st.finite_left[j]),
            "finite_right": int(st.finite_right[j]),
            "missing_default_left": int(st.missing_left[j]),
            "missing_default_right": int(st.missing_right[j]),
            "no_finite_opposite": int(st.no_opp[j]),
            "one_ulp_crossing": int(st.one_ulp[j]),
            "min_distance": float(md) if np.isfinite(md) else None,
        })
    finite = int(st.finite_left.sum() + st.finite_right.sum())
    missing = int(st.missing_left.sum() + st.missing_right.sum())
    report = {
        "schema": SCHEMA,
        "nrows": int(nrows),
        "nfeatures": int(nfeat),
        "ntrees": int(ntrees),
        "matrix_dtype": str(matrix.dtype),
        "decision_semantics": "float32；NaN 走 default_left；否則 value < threshold 走左，相等走右",
        "distance_semantics": (
            "左分支：opposite=threshold；右分支：opposite=nextafter(threshold,-inf) in float32；"
            "distance=|opposite-value| 以 float64 計算；opposite 為 -inf 時計入 no_finite_opposite"
        ),
        "total_decisions": finite + missing,
        "finite_decisions": finite,
        "missing_decisions": missing,
        "no_finite_opposite_count": int(st.no_opp.sum()),
        "one_ulp_crossing_count": int(st.one_ulp.sum()),
        "features": features,
        "max_examples": max_examples,
        "nearest": st.examples(),
        "nearest_order": "(distance, row, tree, node) 升冪",
        "notes": list(_NOTES),
    }
    return leaves, report
