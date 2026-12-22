#!/usr/bin/env python3
"""Offline temporal validator for equity revenue research (stdlib only).

Signal-only: for each decision instant it reports which caller-supplied record
revisions were usable under the stated evidence. It never fetches data, never
verifies that the evidence is true, and is NOT permission to trade at any past
close/price. No execution or trading-calendar modelling is performed.

CLI: python validator.py INPUT.json  -> JSON on stdout; structured error on
stderr with nonzero exit status on invalid input.
"""
from __future__ import annotations

import copy
import json
import math
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

MODES = ("market", "system")
CONVENTIONS = ("period_10", "period_plus1_10", "unknown")
KEY_FIELDS = ("issuer_id", "metric", "accounting_basis", "unit", "currency", "period_month")
DERIVED_FIELDS = (
    "available_at", "availability_basis", "quarantine_reason",
    "publication_bound_at", "publication_precision", "evidence_independently_verified",
)
TOP_LEVEL_FIELDS = {"records", "decisions", "mode", "delay_seconds", "description"}
NOTICE = (
    "Signal-only snapshots computed from caller-supplied evidence. Evidence truth, "
    "revision-history completeness and data correctness are NOT verified. No execution "
    "model, no OHLC; not permission to trade at any past close/price."
)
_MONTH_RE = re.compile(r"([0-9]{4})-([0-9]{2})")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)


# ---------------------------------------------------------------- primitives
def _month(value, field):
    m = _MONTH_RE.fullmatch(value) if isinstance(value, str) else None
    if not m:
        raise ValueError(f"{field} must be a YYYY-MM string, got {value!r}")
    year, month = int(m[1]), int(m[2])
    if year < 1 or not 1 <= month <= 12:
        raise ValueError(f"{field} has invalid year/month: {value!r}")
    return year, month


def _previous_month(year, month):
    year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    if year < 1:
        raise ValueError("month arithmetic underflows year 0001")
    return year, month


def _date(value, field):
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValueError(f"{field} must be a YYYY-MM-DD string, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} is not a real calendar date: {value!r}") from None


def _ts(value, field):
    if not isinstance(value, str) or not _TIMESTAMP_RE.fullmatch(value):
        raise ValueError(f"{field} must use YYYY-MM-DDTHH:MM:SS[.ffffff] with Z or +/-HH:MM; "
                         "naive or finer-than-microsecond timestamps are rejected")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} is not a valid ISO-8601 timestamp: {value!r}") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field} must include a UTC offset (naive rejected): {value!r}")
    return dt.astimezone(timezone.utc)


def _opt_ts(rec, field):
    return None if rec.get(field) is None else _ts(rec[field], field)


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _flag(rec, field):
    if field not in rec:
        return False
    if not isinstance(rec[field], bool):
        raise ValueError(f"{field} must be a JSON boolean when provided")
    return rec[field]


def _check_mode(mode):
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(
            f"unsupported mode {mode!r}: only 'market' or 'system' (no legacy/approximate mode)")


def _check_delay(delay):
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        raise ValueError("delay_seconds must be a number")
    if isinstance(delay, float) and not math.isfinite(delay):
        raise ValueError("delay_seconds must be finite")
    if delay < 0:
        raise ValueError("delay_seconds must be nonnegative")
    _delay_delta(delay)
    return delay


def _delay_delta(delay):
    micros = Decimal(str(delay)) * 1_000_000
    if micros != micros.to_integral_value():
        raise ValueError("delay_seconds must have whole-microsecond precision")
    try:
        return timedelta(microseconds=int(micros))
    except OverflowError:
        raise ValueError("delay_seconds is out of range") from None


def _zone(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("publication_timezone must be a nonempty IANA name")
    try:
        return ZoneInfo(name)
    except Exception:  # ZoneInfoNotFoundError, ValueError, OSError variants
        raise ValueError(f"unknown publication_timezone: {name!r}") from None


def _key(rec):
    return tuple(rec[f] for f in KEY_FIELDS)


# ---------------------------------------------------------------- month
def normalize_month(record):
    """Return a new dict with period_month / legacy_label_date / label_convention."""
    if not isinstance(record, dict):
        raise ValueError("record must be a JSON object")
    out = dict(record)
    conv = record.get("label_convention")
    conv = "unknown" if conv is None else conv  # absent means unknown; never guessed
    if not isinstance(conv, str) or conv not in CONVENTIONS:
        raise ValueError(f"label_convention must be one of {CONVENTIONS}, got {conv!r}")
    label = record.get("legacy_label_date")
    explicit = None if record.get("period_month") is None else _month(record["period_month"], "period_month")
    derived = None
    if label is not None:
        d = _date(label, "legacy_label_date")
        if conv != "unknown":
            if d.day != 10:
                raise ValueError(f"{conv} requires a day-10 legacy label, got {label!r}")
            derived = _previous_month(d.year, d.month) if conv == "period_plus1_10" else (d.year, d.month)
    if explicit is not None and derived is not None and explicit != derived:
        raise ValueError(f"period_month {record['period_month']!r} disagrees with legacy label "
                         f"{label!r} under {conv}")
    final = explicit if explicit is not None else derived
    if final is None:
        raise ValueError("explicit period_month required (no legacy label)" if label is None else
                         "label_convention unknown: explicit period_month required (never inferred)")
    out["period_month"] = f"{final[0]:04d}-{final[1]:02d}"
    out["legacy_label_date"] = label
    out["label_convention"] = conv
    req = record.get("requested_period_month")
    if req is not None:
        _month(req, "requested_period_month")
        if req != out["period_month"]:
            raise ValueError(f"requested_period_month {req!r} != normalized period_month "
                             f"{out['period_month']!r}")
    return out


# ---------------------------------------------------------------- availability
def _publication(rec):
    at, day, tz = rec.get("published_at"), rec.get("published_date"), rec.get("publication_timezone")
    if at is not None:
        if day is not None or tz is not None:
            raise ValueError("published_at is mutually exclusive with published_date/publication_timezone")
        t = _ts(at, "published_at")
        return {"precision": "exact", "earliest": t, "latest": t}
    if day is None:
        if tz is not None:
            raise ValueError("publication_timezone given without published_date")
        return None
    if tz is None:
        raise ValueError("published_date requires publication_timezone")
    d, zone = _date(day, "published_date"), _zone(tz)
    try:
        start = datetime.combine(d, time(0), tzinfo=zone)
        end = datetime.combine(d + timedelta(days=1), time(0), tzinfo=zone)  # next local midnight
    except OverflowError:
        raise ValueError("published_date out of range") from None
    return {"precision": "day", "earliest": start.astimezone(timezone.utc),
            "latest": end.astimezone(timezone.utc)}


def _derive(record, mode, delay):
    if isinstance(record, dict):
        clash = sorted(f for f in DERIVED_FIELDS if f in record)
        if clash:
            raise ValueError(f"input record must not contain derived fields: {clash}")
    rec = normalize_month(record)
    for f in KEY_FIELDS:
        if not isinstance(rec.get(f), str) or not rec[f].strip():
            raise ValueError(f"business key field {f} must be a nonempty string")
    value = rec.get("value")
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))):
        raise ValueError("value must be a finite JSON number")

    reasons = []
    for f in ("source", "revision_id"):
        v = rec.get(f)
        if v is None or (isinstance(v, str) and not v.strip()):
            reasons.append(f"missing_{f}")
        elif not isinstance(v, str):
            raise ValueError(f"{f} must be a string")
    seq = rec.get("revision_seq")
    if seq is None:
        reasons.append("missing_revision_seq")
    elif isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValueError("revision_seq must be a positive integer (adapter-supplied)")

    history = _flag(rec, "revision_history_complete")
    pub_ok = _flag(rec, "publication_verified")
    seen_ok = _flag(rec, "first_seen_verified")
    _flag(rec, "backfill")  # type-checked only; never changes time
    pub = _publication(rec)
    seen = _opt_ts(rec, "first_seen_at")
    processed = _opt_ts(rec, "processed_at")
    if seen is not None and processed is not None and processed < seen:
        raise ValueError("processed_at is earlier than first_seen_at")
    if pub is not None and seen is not None and pub["earliest"] > seen:
        raise ValueError("earliest possible publication is later than first_seen_at "
                         "(contradictory evidence)")

    bound = pub["latest"] if pub is not None and pub_ok else None
    pub_name = None if pub is None else ("exact" if pub["precision"] == "exact" else "day_bound")
    missing_pub = "unknown" if pub is None else "unverified"
    if mode == "market":
        parts = [] if bound is None else [(f"verified_publication_{pub_name}", bound)]
        if bound is None:
            reasons.append(f"publication_{missing_pub}")
        suffix = ""
    else:
        if seen is None:
            reasons.append("first_seen_unknown")
        elif not seen_ok:
            reasons.append("first_seen_unverified")
        parts = [("first_seen", seen)]
        if bound is not None:
            parts.append((f"verified_publication_{pub_name}", bound))
        if processed is not None:
            parts.append(("processed_at", processed))
        suffix = "" if bound is not None else f";publication_not_used:{missing_pub}"

    available = basis = None
    if not reasons:
        available = max(t for _, t in parts) + _delay_delta(delay)
        basis = f"{mode}:max({','.join(n for n, _ in parts)})+delay_seconds{suffix}"
    rec.update({
        "available_at": None if available is None else _iso(available),
        "availability_basis": basis,
        "quarantine_reason": ",".join(reasons) or None,
        "publication_bound_at": None if pub is None else _iso(pub["latest"]),
        "publication_precision": None if pub is None else pub["precision"],
        "revision_history_complete": history,
        "evidence_independently_verified": False,
    })
    return {"rec": rec, "available": available, "verified_pub": pub if pub_ok else None}


def derive_availability(record, mode, delay_seconds=0):
    """Normalized copy of record plus available_at (UTC) / basis / quarantine_reason."""
    _check_mode(mode)
    return _derive(record, mode, _check_delay(delay_seconds))["rec"]


# ---------------------------------------------------------------- set validation
def _check_group(key, group):
    ids, seqs = set(), set()
    for it in group:
        rid, seq = it["rec"].get("revision_id"), it["rec"].get("revision_seq")
        if isinstance(rid, str) and rid.strip():
            if rid in ids:
                raise ValueError(f"duplicate revision_id {rid!r} for {list(key)} (dedupe explicitly)")
            ids.add(rid)
        if seq is not None:
            if seq in seqs:
                raise ValueError(f"duplicate revision_seq {seq} for {list(key)} (dedupe explicitly)")
            seqs.add(seq)
    dated = sorted((it for it in group if it["verified_pub"] is not None
                    and it["rec"].get("revision_seq") is not None),
                   key=lambda it: it["rec"]["revision_seq"])
    exact, floor = {}, None  # floor = (max earliest-possible publication so far, seq)
    for it in dated:
        pub, seq = it["verified_pub"], it["rec"]["revision_seq"]
        if pub["precision"] == "exact":
            if pub["latest"] in exact:
                raise ValueError(f"revision_seq {exact[pub['latest']]} and {seq} share an identical "
                                 f"exact publication instant for {list(key)} (ambiguous)")
            exact[pub["latest"]] = seq
        if floor is not None and pub["latest"] < floor[0]:
            raise ValueError(f"revision_seq {seq} was published before revision_seq {floor[1]} "
                             f"for {list(key)} (decreasing chronology)")
        if floor is None or pub["earliest"] > floor[0]:
            floor = (pub["earliest"], seq)


def _prepare(records, mode, delay):
    if not isinstance(records, list):
        raise ValueError("records must be a JSON array")
    items = []
    for i, record in enumerate(records):
        try:
            items.append(_derive(record, mode, delay))
        except ValueError as exc:
            raise ValueError(f"records[{i}]: {exc}") from None
    groups = {}
    for it in items:
        groups.setdefault(_key(it["rec"]), []).append(it)
    for key in sorted(groups):
        _check_group(key, groups[key])
    return items


def _quarantine_sort(rec):
    return (_key(rec), rec.get("revision_id") or "", rec.get("revision_seq") or 0,
            json.dumps(rec, sort_keys=True, default=str))


def _snapshot(items, decision_at, mode, delay):
    decision = _ts(decision_at, "decision_at")
    best, quarantined = {}, []
    for it in items:
        rec = it["rec"]
        if rec["quarantine_reason"] is not None:
            quarantined.append(rec)
        elif it["available"] < decision:  # strict: equality excluded
            k = _key(rec)
            if k not in best or rec["revision_seq"] > best[k]["revision_seq"]:
                best[k] = rec
    return {
        "mode": mode,
        "decision_at": _iso(decision),
        "delay_seconds": delay,
        "selected": [copy.deepcopy(best[k]) for k in sorted(best)],
        "quarantined": [copy.deepcopy(r) for r in sorted(quarantined, key=_quarantine_sort)],
    }


def snapshot(records, decision_at, mode, delay_seconds=0):
    """Validate the whole set, then select highest eligible revision_seq per business key."""
    _check_mode(mode)
    delay = _check_delay(delay_seconds)
    return _snapshot(_prepare(records, mode, delay), decision_at, mode, delay)


def run(payload):
    if not isinstance(payload, dict):
        raise ValueError("input must be a JSON object")
    unknown = sorted(set(payload) - TOP_LEVEL_FIELDS)
    if unknown:
        raise ValueError(f"unknown top-level fields: {unknown}")
    mode = payload.get("mode")
    _check_mode(mode)
    delay = _check_delay(payload.get("delay_seconds", 0))
    decisions = payload.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("decisions must be a nonempty array of aware ISO timestamps")
    parsed = [_ts(d, f"decisions[{i}]") for i, d in enumerate(decisions)]
    for i in range(1, len(parsed)):
        if parsed[i] <= parsed[i - 1]:
            raise ValueError(f"decisions must strictly increase in UTC (unsorted/duplicate at index {i})")
    if "records" not in payload:
        raise ValueError("records is required")
    items = _prepare(payload["records"], mode, delay)
    return {
        "tool": "temporal-validator",
        "signal_only": True,
        "evidence_independently_verified": False,
        "notice": NOTICE,
        "mode": mode,
        "delay_seconds": delay,
        "snapshots": [_snapshot(items, d, mode, delay) for d in decisions],
    }


# ---------------------------------------------------------------- CLI
def _fail(kind, message):
    json.dump({"error": {"type": kind, "message": message}}, sys.stderr)
    sys.stderr.write("\n")
    return 2


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant {name} not allowed")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        return _fail("usage", "usage: validator.py INPUT.json")
    try:
        with open(args[0], encoding="utf-8") as fh:
            payload = json.load(fh, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
        # Also reject numeric exponent overflow in preserved metadata, before stdout.
        json.dumps(payload, allow_nan=False)
        result = run(payload)
    except OSError as exc:
        return _fail("io_error", str(exc))
    except json.JSONDecodeError as exc:
        return _fail("invalid_json", str(exc))
    except (ValueError, OverflowError) as exc:
        return _fail("invalid_input", str(exc))
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
