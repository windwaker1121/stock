"""u25_stock_all_delaysell.ipynb cell 29 評分情境重播(凍結模型、不訓練)。
Python 3.7 / pandas 0.24 / numpy 1.19 / xgboost 1.2。"""
import hashlib
import json
import os
import warnings

import numpy as np
import pandas as pd
import xgboost as xgb

SHA256 = "fdc937cde869e412c01d1d7132ba589b4089610f6f593ccb91fa2db9627db7d2"
EXPECTED = {
    "nofil_train": [54400, 118],
    "regular_prefilter": [202160, 117],
    "regular_filtered_before_dropna": [191309, 117],
    "regular_filtered_train": [37529, 118],
    "regular_unfiltered_train": [39386, 118],
    "nofil_filtered_before_dropna": [354084, 117],
    "cell29_subset": [7390, 118],
    "periods": 58,
    "score": 3.0102115469887605,
}
FEE = 1 - 3 / 1000 - 1.425 / 1000 * 2 * 0.6


def _label(df, opens, dates):
    # 日期以本資料集(.loc 之後)自行計算,排除缺漏日期
    dates = sorted(pd.Index(df.index.get_level_values("date")).dropna().unique())
    P = opens.shift(-1).reindex(dates, method="bfill")
    r = P.shift(-1) / P
    out = df.copy()
    out.index.names = ["stock_id", "date"]
    rk = r.rank(axis=1, pct=True).unstack()
    rt = r.unstack()
    rk.index.names = ["stock_id", "date"]
    rt.index.names = ["stock_id", "date"]
    out["rank"] = rk  # 依索引對齊指派,不 join、不重排
    out["return"] = rt
    return out


def _filter(df, feats):
    keep = np.ones(len(df), dtype=bool)
    for c in feats:  # 以原始未過濾分布的分位數,嚴格界外才移除
        lo, hi = df[c].quantile(0.001), df[c].quantile(0.999)
        s = df[c].values
        keep &= ~((s < lo) | (s > hi))
    return df[keep]


def _train(df):
    d = df.dropna(how="any").reset_index().set_index("date")
    return d[d.index <= pd.Timestamp("2015-12-31")]


def _ratio(x):
    x = np.asarray(x, dtype="float64") if not hasattr(x, "astype") else x.astype("float64")
    with np.errstate(all="ignore"):  # 允許溢位 -> inf/inf = NaN
        return (np.exp(x) - np.exp(-x)) / (np.exp(x) + np.exp(-x))


def _clean(o):
    """轉成可序列化物件;NaN/inf -> None,確保 JSON 不含 NaN。"""
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (float, np.floating)):
        return float(o) if np.isfinite(o) else None
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (bool, int, str)) or o is None:
        return o
    return str(o)


def run(dataset, opens, initial, pool, cols, model_path, out):
    with open(model_path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    if digest != SHA256:
        raise ValueError("model sha256 mismatch: " + digest)
    if os.listdir(out):
        raise ValueError("out must be empty")
    cols = list(cols)
    feats = list(dataset.columns)
    counts = {}

    nofil = _label(dataset, opens, None)
    regular = _label(dataset.loc[initial], opens, None)
    counts["regular_prefilter"] = list(regular.shape)
    counts["nofil_train_unfiltered"] = list(_train(nofil).shape)
    counts["regular_unfiltered_train"] = list(_train(regular).shape)
    rf = _filter(regular, feats)
    counts["regular_filtered_before_dropna"] = list(rf.shape)
    counts["regular_filtered_train"] = list(_train(rf).shape)
    del rf
    nf = _filter(nofil, feats)
    counts["nofil_filtered_before_dropna"] = list(nf.shape)
    del nofil

    # cell 29 訓練子集(僅記錄,不訓練)
    tr = _train(nf)
    del nf
    counts["nofil_train"] = list(tr.shape)  # 篩選後、完整樣本、2015(含)以前
    tr[feats] = _ratio(tr[feats])
    sub = tr.reset_index().set_index("date")
    sub = sub[feats + ["rank", "return", "stock_id"]]
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        sub = (sub.reset_index().set_index("stock_id").loc[pool]
               .reset_index().set_index("date").fillna(-900))
    counts["cell29_subset"] = list(sub.shape)
    present = set(tr["stock_id"])
    missing = [i for i in pool if i not in present]
    mat = np.ascontiguousarray(sub[cols].values, dtype="float64")
    subset = {"missing_ids": missing, "warnings": [str(x.message) for x in w],
              "matrix_sha256": hashlib.sha256(mat.tobytes()).hexdigest()}

    # cell 29 評分
    sc = regular.dropna(subset=cols + ["return"]).reset_index()
    sc = sc[(sc["date"] >= "2016-01-01") & (sc["date"] <= "2020-11-17")]
    if sc.empty:
        raise ValueError("no scoring months")
    X = _ratio(sc[cols].values)
    bst = xgb.Booster({"predictor": "cpu_predictor", "nthread": 1})
    bst.load_model(model_path)
    bst.feature_names = cols
    sc["score"] = bst.predict(xgb.DMatrix(X, feature_names=cols))
    rows = []
    for d, g in sc.groupby("date"):
        top = g[g["score"] == g["score"].max()]  # 同分全取
        rows.append({"date": d, "ids": " ".join(top["stock_id"]),
                     "score": top["score"].iloc[0],
                     "return": top["return"].mean() * FEE})
    res = pd.DataFrame(rows, columns=["date", "ids", "score", "return"])
    res["multiple"] = res["return"].cumprod()
    res.to_csv(os.path.join(out, "replay.csv"), index=False)
    final = float(res["return"].prod() ** (1 / 5))
    counts["periods"] = len(res)

    # cell 34: 以第一個評分日的實際評分列,resultReg_fil0 由計算分數填入,
    # 讀取 resultReg_all0 的預期 KeyError(不修復)
    first_date = res["date"].iloc[0]
    g0 = sc[sc["date"] == first_date].copy()
    g0["resultReg_fil0"] = g0["score"]
    try:
        g0["resultReg_all0"]
        c34 = {"date": first_date, "columns": list(g0.columns), "keyerror": None}
    except KeyError as e:
        c34 = {"date": first_date, "columns": list(g0.columns),
               "keyerror": repr(e)}

    diag = {"status": "candidate only; historical exact prices and trial unknown",
            "actual": counts, "expected": EXPECTED, "score": final,
            "expected_score": EXPECTED["score"],
            "score_diff": final - EXPECTED["score"],
            "periods": len(res), "expected_periods": EXPECTED["periods"],
            "periods_match": len(res) == EXPECTED["periods"],
            "top_score_max": float(res["score"].max()),
            "cell29_subset": subset, "cell34": c34}
    diag = _clean(diag)
    with open(os.path.join(out, "diagnostic.json"), "w") as f:
        json.dump(diag, f, indent=2, ensure_ascii=False, allow_nan=False)
    return diag
