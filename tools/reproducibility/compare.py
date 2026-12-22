#!/usr/bin/env python3
"""Compare two probe.py reports (baseline vs candidate). Pure stdlib, Python 3.7+.

Fail closed: any missing / mismatched / non-finite input is rejected.
Exit codes: 0 = pass, 1 = numeric tolerance or decision change exceeded,
2 = invalid or incompatible input (contract mismatch, bad JSON, bad CLI).

No returns are computed; there is no real return data here.
"""
import argparse
import hashlib
import json
import math
import os
import sys

PROBE_SCHEMA = "xgb-numeric-repro-probe/1"
COMPARE_SCHEMA = "xgb-numeric-repro-compare/1"
EXIT_PASS, EXIT_LIMIT, EXIT_INVALID = 0, 1, 2

# Fields that must be present and identical (canonical JSON) in both reports.
CONTRACT_FIELDS = [
    ("schema",),
    ("fixture", "generator_version"),
    ("fixture", "fixture_sha256"),
    ("fixture", "features_sha256"),
    ("fixture", "labels_sha256"),
    ("fixture", "keys_sha256"),
    ("fixture", "test_keys_sha256"),
    ("fixture", "feature_names"),
    ("fixture", "feature_names_sha256"),
    ("fixture", "features_dtype"),
    ("fixture", "features_shape"),
    ("fixture", "labels_dtype"),
    ("fixture", "labels_shape"),
    ("train", "params"),
    ("train", "num_boost_round"),
]

TOP2_RULE = ("fixed Top2: sort by score desc, ties by stock_id string asc, take 2 "
             "(differs from the current threshold strategy)")
THRESHOLD_RULE = ("current-style threshold: select every stock with score >= the "
                  "second-highest score in the period (may select more than 2)")


class InvalidInput(Exception):
    pass


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def keys_hash(keys):
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()


def _reject_constant(name):
    raise InvalidInput("non-finite JSON constant %s" % name)


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise InvalidInput("non-finite JSON number %s" % text)
    return value


def _no_duplicate_keys(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise InvalidInput("duplicate JSON object key %r" % k)
        obj[k] = v
    return obj


def load_report(path, label):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as exc:
        raise InvalidInput("%s: cannot read %s: %s" % (label, path, exc))
    try:
        doc = json.loads(data.decode("utf-8"), parse_constant=_reject_constant,
                         parse_float=_finite_float, object_pairs_hook=_no_duplicate_keys)
    except InvalidInput as exc:
        raise InvalidInput("%s: %s" % (label, exc))
    except ValueError as exc:
        raise InvalidInput("%s: invalid JSON: %s" % (label, exc))
    if not isinstance(doc, dict):
        raise InvalidInput("%s: report is not a JSON object" % label)
    return doc, hashlib.sha256(data).hexdigest()


def get_field(doc, path, label):
    cur = doc
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            raise InvalidInput("%s: missing field %s" % (label, ".".join(path)))
        cur = cur[part]
    return cur


def is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def validate_report(doc, label):
    """Return validated predictions [(key, date, stock_id, pred)]."""
    if doc.get("schema") != PROBE_SCHEMA:
        raise InvalidInput("%s: schema is %r, expected %r" % (label, doc.get("schema"), PROBE_SCHEMA))
    if doc.get("status") != "ok":
        raise InvalidInput("%s: probe status is %r (reasons: %r)" % (label, doc.get("status"), doc.get("reasons")))
    for path in CONTRACT_FIELDS:
        get_field(doc, path, label)
    fx = doc["fixture"]
    names = fx["feature_names"]
    if not (isinstance(names, list) and names and all(isinstance(n, str) for n in names)
            and len(set(names)) == len(names)):
        raise InvalidInput("%s: feature_names must be a non-empty list of unique strings" % label)
    if hashlib.sha256(canonical(names).encode("utf-8")).hexdigest() != fx["feature_names_sha256"]:
        raise InvalidInput("%s: feature_names do not match feature_names_sha256" % label)
    if fx["features_dtype"] != "<f4" or fx["labels_dtype"] != "<f4":
        raise InvalidInput("%s: fixture dtype must be '<f4'" % label)
    shape = fx["features_shape"]
    if not (isinstance(shape, list) and len(shape) == 2 and all(isinstance(v, int) for v in shape)
            and shape[1] == len(names)):
        raise InvalidInput("%s: features_shape inconsistent with feature_names" % label)
    if not isinstance(doc["train"]["params"], dict) or not isinstance(doc["train"]["num_boost_round"], int):
        raise InvalidInput("%s: train params / num_boost_round malformed" % label)

    preds = get_field(doc, ("predictions",), label)
    if not isinstance(preds, list) or not preds:
        raise InvalidInput("%s: predictions must be a non-empty list" % label)
    out, seen = [], set()
    for i, p in enumerate(preds):
        if not isinstance(p, dict):
            raise InvalidInput("%s: predictions[%d] is not an object" % (label, i))
        for k in ("key", "date", "stock_id"):
            if not isinstance(p.get(k), str) or not p.get(k):
                raise InvalidInput("%s: predictions[%d].%s missing or not a string" % (label, i, k))
        if "pred" not in p or not is_number(p["pred"]):
            raise InvalidInput("%s: predictions[%d].pred missing or not a finite number" % (label, i))
        if p["key"] != p["date"] + "|" + p["stock_id"]:
            raise InvalidInput("%s: predictions[%d].key does not equal date|stock_id" % (label, i))
        if p["key"] in seen:
            raise InvalidInput("%s: duplicate sample key %s" % (label, p["key"]))
        seen.add(p["key"])
        out.append((p["key"], p["date"], p["stock_id"], float(p["pred"])))
    if keys_hash([r[0] for r in out]) != fx["test_keys_sha256"]:
        raise InvalidInput("%s: prediction key order does not match fixture.test_keys_sha256" % label)
    return out


def group_periods(rows, label):
    order, groups, last = [], {}, None
    for key, date, sid, pred in rows:
        if date not in groups:
            groups[date] = []
            order.append(date)
        elif date != last:
            raise InvalidInput("%s: rows of period %s are not contiguous" % (label, date))
        groups[date].append((sid, pred))
        last = date
    for date in order:
        if len(groups[date]) < 3:
            raise InvalidInput("%s: period %s has fewer than 3 stocks" % (label, date))
    return order, groups


def decide(rows, atol, rtol):
    ordered = sorted(rows, key=lambda r: (-r[1], r[0]))
    desc = sorted((s for _, s in rows), reverse=True)
    thr = desc[1]
    s2, s3 = desc[1], desc[2]
    gap = s2 - s3
    margin = (atol + rtol * abs(s2)) + (atol + rtol * abs(s3))
    return {
        "top2": [r[0] for r in ordered[:2]],
        "threshold": thr,
        "threshold_selected": sorted(sid for sid, s in rows if s >= thr),
        "score_2nd": s2,
        "score_3rd": s3,
        "gap_2nd_3rd": gap,
        "tie_at_boundary": gap == 0,
        # risk: 2nd/3rd could swap if each moved by its tolerance
        "boundary_risk": gap <= margin,
    }


def compare_reports(base, cand, atol, rtol, result):
    reasons = result["reasons"]
    b_rows = validate_report(base, "baseline")
    c_rows = validate_report(cand, "candidate")
    b_keys, c_keys = [r[0] for r in b_rows], [r[0] for r in c_rows]
    if b_keys != c_keys:
        if sorted(b_keys) == sorted(c_keys):
            raise InvalidInput("sample key order differs between baseline and candidate")
        raise InvalidInput("sample key sets differ between baseline and candidate")
    mismatches = []
    for path in CONTRACT_FIELDS:
        if canonical(get_field(base, path, "baseline")) != canonical(get_field(cand, path, "candidate")):
            mismatches.append(".".join(path))
    if mismatches:
        raise InvalidInput("contract mismatch: %s" % ", ".join(mismatches))

    # ---- numeric
    errs, exceed, worst = [], 0, []
    for (key, _, _, b), (_, _, _, c) in zip(b_rows, c_rows):
        err = abs(c - b)
        limit = atol + rtol * abs(b)
        errs.append(err)
        if not (err <= limit):
            exceed += 1
        worst.append((err, key, b, c, limit))
    worst.sort(key=lambda w: (-w[0], w[1]))
    max_abs = max(errs)
    rmse = math.sqrt(sum(e * e for e in errs) / len(errs))
    result["numeric"] = {
        "n_samples": len(errs),
        "max_abs_error": max_abs,
        "rmse": rmse,
        "exceed_count": exceed,
        "worst": [{"key": k, "baseline": b, "candidate": c, "abs_error": e, "limit": lim}
                  for e, k, b, c, lim in worst[:5]],
    }
    if not (math.isfinite(max_abs) and math.isfinite(rmse)):
        reasons.append("non-finite error metric")
    if exceed:
        reasons.append("numeric: %d sample(s) exceed atol + rtol*abs(baseline)" % exceed)

    # ---- decisions
    order, b_groups = group_periods(b_rows, "baseline")
    _, c_groups = group_periods(c_rows, "candidate")
    periods, n_top2, n_thr, n_risk = [], 0, 0, 0
    for date in order:
        bd = decide(b_groups[date], atol, rtol)
        cd = decide(c_groups[date], atol, rtol)
        top2_changed = set(bd["top2"]) != set(cd["top2"])
        thr_changed = bd["threshold_selected"] != cd["threshold_selected"]
        risk = bd["boundary_risk"] or cd["boundary_risk"]
        n_top2 += top2_changed
        n_thr += thr_changed
        n_risk += risk
        periods.append({
            "date": date,
            "baseline": bd,
            "candidate": cd,
            "top2_set_changed": top2_changed,
            "top2_order_changed": bd["top2"] != cd["top2"],
            "top2_added": sorted(set(cd["top2"]) - set(bd["top2"])),
            "top2_removed": sorted(set(bd["top2"]) - set(cd["top2"])),
            "threshold_selection_changed": thr_changed,
            "threshold_added": sorted(set(cd["threshold_selected"]) - set(bd["threshold_selected"])),
            "threshold_removed": sorted(set(bd["threshold_selected"]) - set(cd["threshold_selected"])),
            "threshold_count_baseline": len(bd["threshold_selected"]),
            "threshold_count_candidate": len(cd["threshold_selected"]),
            "boundary_risk": risk,
        })
    result["decisions"] = {
        "top2_rule": TOP2_RULE,
        "threshold_rule": THRESHOLD_RULE,
        "boundary_risk_rule": "gap(2nd,3rd) <= tol(2nd) + tol(3rd), tol(x) = atol + rtol*abs(x); "
                              "informational, not a failure by itself",
        "n_periods": len(order),
        "top2_changed_periods": n_top2,
        "threshold_changed_periods": n_thr,
        "boundary_risk_periods": n_risk,
        "periods": periods,
    }
    if n_top2:
        reasons.append("decision: fixed Top2 holdings changed in %d period(s)" % n_top2)
    if n_thr:
        reasons.append("decision: threshold selection changed in %d period(s)" % n_thr)


def env_summary(doc):
    imports = doc.get("imports") if isinstance(doc.get("imports"), dict) else {}
    env = doc.get("environment") if isinstance(doc.get("environment"), dict) else {}
    return {
        "python": env.get("python_version_info"),
        "machine": env.get("machine"),
        "versions": dict((k, v.get("version")) for k, v in sorted(imports.items()) if isinstance(v, dict)),
    }


def tolerance(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number: %r" % text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("tolerance must be finite and >= 0")
    return value


def sanitize(obj):
    if isinstance(obj, float) and not math.isfinite(obj):
        return repr(obj)
    if isinstance(obj, dict):
        return dict((k, sanitize(v)) for k, v in obj.items())
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    return obj


def main(argv=None):
    ap = argparse.ArgumentParser(description="Compare two probe reports (fail closed)")
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--atol", required=True, type=tolerance, help="absolute tolerance (explicit; 0 allowed)")
    ap.add_argument("--rtol", required=True, type=tolerance, help="relative tolerance (explicit; 0 allowed)")
    ap.add_argument("--output", required=True, help="comparison JSON path (must not exist)")
    args = ap.parse_args(argv)

    out = os.path.abspath(args.output)
    if out in (os.path.abspath(args.baseline), os.path.abspath(args.candidate)) or os.path.exists(out):
        print("refusing to write output over an existing file: %s" % out, file=sys.stderr)
        return EXIT_INVALID

    result = {"schema": COMPARE_SCHEMA, "status": "invalid", "reasons": [],
              "tolerance": {"atol": args.atol, "rtol": args.rtol,
                            "rule": "fail if abs(candidate - baseline) > atol + rtol*abs(baseline)"},
              "inputs": {"baseline": args.baseline, "candidate": args.candidate},
              "returns": "not computed (no real return data)"}
    code = EXIT_INVALID
    try:
        base, b_sha = load_report(args.baseline, "baseline")
        cand, c_sha = load_report(args.candidate, "candidate")
        result["inputs"]["baseline_sha256"] = b_sha
        result["inputs"]["candidate_sha256"] = c_sha
        result["environments"] = {"baseline": env_summary(base), "candidate": env_summary(cand)}
        compare_reports(base, cand, args.atol, args.rtol, result)
        code = EXIT_LIMIT if result["reasons"] else EXIT_PASS
        result["status"] = "fail" if result["reasons"] else "pass"
    except InvalidInput as exc:
        result["reasons"].append("invalid input: %s" % exc)
        result.pop("numeric", None)
        result.pop("decisions", None)
    result["exit_code"] = code
    try:
        with open(out, "x", encoding="utf-8") as f:
            json.dump(sanitize(result), f, indent=2, sort_keys=True, allow_nan=False)
            f.write("\n")
    except OSError as exc:
        print("cannot write output: %s" % exc, file=sys.stderr)
        return EXIT_INVALID
    print("status=%s exit=%d output=%s" % (result["status"], code, out))
    for r in result["reasons"]:
        print("reason: %s" % r, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
