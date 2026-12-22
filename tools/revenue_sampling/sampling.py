"""Synthetic event-study assembler: exact accounting-month revenue ratios per decision.

Signal-only research profile. For every caller-declared series and every decision
instant it asks the pinned ``validator.run`` which revisions were usable (strict
``available_at < decision_at``), anchors on the latest available period_month of
that series and computes ``anchor-k`` / ``anchor-k-1`` month ratios.

This is NOT the original model ``mom(n)`` column (``(rev/rev.shift(1)).shift(n)``);
lags are calendar accounting months, never decision rows. No I/O, no environment,
no current time, no trading calendar or execution model. Evidence flags are caller
declarations and are not independently verified here.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import validator as _validator

__all__ = ["InputError", "sample_momentum"]

SCHEMA = "revenue-momentum-events/1"
ANCHOR_POLICY = "latest_available_period"
SERIES_FIELDS = ("issuer_id", "metric", "accounting_basis", "unit", "currency")

MAX_RECORDS = 10_000
MAX_DECISIONS = 500
MAX_SERIES = 500
MAX_RECORD_DECISION_CELLS = 500_000
MAX_FEATURE_CELLS = 200_000
MIN_LAG = 0
MAX_LAG = 120
MAX_FIELD_CHARS = 128

STATUS_OK = "ok"
NO_AVAILABLE_PERIOD = "no_available_period"
PERIOD_OUT_OF_RANGE = "period_out_of_range"
NUMERATOR_MISSING = "numerator_missing"
DENOMINATOR_MISSING = "denominator_missing"
ZERO_DENOMINATOR = "zero_denominator"
NONFINITE_RATIO = "nonfinite_ratio"

_MSG_VALIDATOR = "payload rejected by the pinned temporal validator (details withheld)"
_MSG_PAYLOAD = "payload must be a plain dict"
_MSG_RECORDS = "payload.records must be a plain list of at most 10000 items"
_MSG_DECISIONS = "payload.decisions must be a nonempty plain list of at most 500 items"
_MSG_RECORD_CELLS = "len(records) * len(decisions) exceeds 500000"
_MSG_SERIES = "series must be a nonempty list/tuple of at most 500 items"
_MSG_SERIES_ITEM = ("each series item must be a plain dict with exactly issuer_id, metric, "
                    "accounting_basis, unit, currency")
_MSG_SERIES_VALUE = ("series values must be plain str, nonempty after strip, at most 128 "
                     "characters and without NUL")
_MSG_SERIES_DUP = "duplicate series key"
_MSG_LAGS = "lags must be a nonempty list/tuple of distinct plain ints in 0..120"
_MSG_FEATURE_CELLS = "len(series) * len(decisions) * len(lags) exceeds 200000"
_MSG_VALUE = ("every record.value must be a builtin int/float (not bool) convertible to a "
              "finite float")


class InputError(ValueError):
    """Invalid input. Messages are fixed and never echo caller-supplied text."""


_MISSING = object()


# ---------------------------------------------------------------- input checks
def _check_series(series):
    if type(series) not in (list, tuple) or not series or len(series) > MAX_SERIES:
        raise InputError(_MSG_SERIES)
    keys, seen = [], set()
    expected = set(SERIES_FIELDS)
    for item in series:
        if type(item) is not dict or len(item) != len(SERIES_FIELDS) or set(item) != expected:
            raise InputError(_MSG_SERIES_ITEM)
        parts = []
        for field in SERIES_FIELDS:
            value = item[field]
            if (type(value) is not str or not value.strip()
                    or len(value) > MAX_FIELD_CHARS or "\x00" in value):
                raise InputError(_MSG_SERIES_VALUE)
            parts.append(value)  # original string, never trimmed
        key = tuple(parts)
        if key in seen:
            raise InputError(_MSG_SERIES_DUP)
        seen.add(key)
        keys.append(key)
    return sorted(keys)


def _check_lags(lags):
    if type(lags) not in (list, tuple) or not lags:
        raise InputError(_MSG_LAGS)
    for lag in lags:
        if type(lag) is not int or not MIN_LAG <= lag <= MAX_LAG:
            raise InputError(_MSG_LAGS)
    if len(set(lags)) != len(lags):
        raise InputError(_MSG_LAGS)
    return sorted(lags)


def _finite_number(value):
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is int:
        try:
            converted = float(value)
        except OverflowError:
            return False
        return math.isfinite(converted)
    return False  # bool, str, None, subclasses, Decimal, ...


def _check_record_values(records):
    for record in records:
        if not isinstance(record, dict):
            continue  # structural rejection is left to the validator
        value = dict(record).get("value", _MISSING)  # same view the validator copies
        if not _finite_number(value):
            raise InputError(_MSG_VALUE)


def _check_payload(payload, series, lags):
    if type(payload) is not dict:
        raise InputError(_MSG_PAYLOAD)
    records = payload.get("records", _MISSING)
    if type(records) is not list or len(records) > MAX_RECORDS:
        raise InputError(_MSG_RECORDS)
    decisions = payload.get("decisions", _MISSING)
    if type(decisions) is not list or not decisions or len(decisions) > MAX_DECISIONS:
        raise InputError(_MSG_DECISIONS)
    if len(records) * len(decisions) > MAX_RECORD_DECISION_CELLS:
        raise InputError(_MSG_RECORD_CELLS)
    series_keys = _check_series(series)
    lag_list = _check_lags(lags)
    if len(series_keys) * len(decisions) * len(lag_list) > MAX_FEATURE_CELLS:
        raise InputError(_MSG_FEATURE_CELLS)
    _check_record_values(records)
    return records, series_keys, lag_list


def _run_validator(payload):
    rejected = False
    try:
        result = _validator.run(payload)
    except (ValueError, OverflowError):  # the validator's own invalid-input classes
        rejected = True
    if rejected:
        # Raised outside the except block: no message echo, no exception context.
        raise InputError(_MSG_VALIDATOR)
    return result


# ---------------------------------------------------------------- months / time
def _month_minus(anchor, k):
    """Exact calendar subtraction on 'YYYY-MM'; None if it would precede 0001-01."""
    year, month = int(anchor[0:4]), int(anchor[5:7])
    total = year * 12 + (month - 1) - k
    new_year, month0 = divmod(total, 12)
    if new_year < 1:
        return None
    return f"{new_year:04d}-{month0 + 1:02d}"


def _parse_utc(text):
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def _later_available(a, b):
    """Return the original validator string of the later instant (parsed, not lexical)."""
    return a if _parse_utc(a) >= _parse_utc(b) else b


# ---------------------------------------------------------------- assembly
def _operand(rec):
    if rec is None:
        return None
    value = float(rec["value"])
    return {
        "period_month": rec["period_month"],
        "revision_id": rec["revision_id"],
        "revision_seq": rec["revision_seq"],
        "value_float64": value,
        "value_float64_hex": value.hex(),
        "available_at": rec["available_at"],
        "availability_basis": rec["availability_basis"],
        "revision_history_complete": rec["revision_history_complete"],
    }


def _divide(numerator, denominator):
    try:
        return numerator / denominator
    except OverflowError:
        return None


def _feature(anchor, lag, months):
    num_month = den_month = None
    num = den = None
    status, value, feature_at = None, None, None
    if anchor is None:
        status = NO_AVAILABLE_PERIOD
    else:
        num_month = _month_minus(anchor, lag)
        den_month = _month_minus(anchor, lag + 1)
        num = _operand(months.get(num_month)) if num_month is not None else None
        den = _operand(months.get(den_month)) if den_month is not None else None
        if num_month is None or den_month is None:
            status = PERIOD_OUT_OF_RANGE
        elif num is None:
            status = NUMERATOR_MISSING
        elif den is None:
            status = DENOMINATOR_MISSING
        elif den["value_float64"] == 0.0:  # also catches -0.0
            status = ZERO_DENOMINATOR
        else:
            ratio = _divide(num["value_float64"], den["value_float64"])
            if ratio is None or not math.isfinite(ratio):
                status = NONFINITE_RATIO
            else:
                status, value = STATUS_OK, ratio
                feature_at = _later_available(num["available_at"], den["available_at"])
    return {
        "lag": lag,
        "numerator_month": num_month,
        "denominator_month": den_month,
        "status": status,
        "value": value,
        "value_float64_hex": None if value is None else value.hex(),
        "numerator": num,
        "denominator": den,
        "feature_available_at": feature_at,
    }


def _series_dict(key):
    return dict(zip(SERIES_FIELDS, key))


def sample_momentum(payload, series, lags):
    """Assemble exact accounting-month ratio features for each decision and series.

    ``payload`` follows ``validator.run`` (records/decisions/mode/delay_seconds/
    description; mode market or system). Inputs are never modified; the returned
    structure shares no mutable object with the inputs or with other calls.
    """
    records, series_keys, lag_list = _check_payload(payload, series, lags)
    result = _run_validator(payload)
    snapshots = result["snapshots"]
    wanted = set(series_keys)

    rows = []
    for snap in snapshots:
        index = {}
        for rec in snap["selected"]:
            key = tuple(rec[f] for f in SERIES_FIELDS)
            if key in wanted:
                index.setdefault(key, {})[rec["period_month"]] = rec
        for key in series_keys:
            months = index.get(key, {})
            anchor = max(months) if months else None  # fixed-width YYYY-MM
            rows.append({
                "decision_at": snap["decision_at"],
                "series": _series_dict(key),
                "anchor_period_month": anchor,
                "features": [_feature(anchor, lag, months) for lag in lag_list],
            })

    return {
        "schema": SCHEMA,
        "signal_only": True,
        "evidence_independently_verified": False,
        "mode": result["mode"],
        "delay_seconds": result["delay_seconds"],
        "anchor_policy": ANCHOR_POLICY,
        "lags": list(lag_list),
        "series": [_series_dict(key) for key in series_keys],
        "rows": rows,
        "offline_quality": {
            "scope": "whole_input_not_historical_feature",
            "input_records": len(records),
            "quarantined_records": len(snapshots[0]["quarantined"]),
        },
    }
