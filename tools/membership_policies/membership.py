"""Signal-only target-membership state machine (research proposal).

Pure standard-library module. It performs no I/O and computes no prices,
orders, trades, weights, returns, costs or PnL. It only maps a sequence of
already-ranked signal events to proposed fixed-slot target memberships.

Public API:
    simulate_membership(events, policy) -> dict
    MembershipError(ValueError)
"""

import datetime
import math
import struct

__all__ = ["MembershipError", "simulate_membership"]

SCHEMA = "membership-policy/1"
PROFILE = "signal_membership_only"
SLOTS = 2
POLICY_HOLD_RANK = {"direct2": 2, "buffer2_hold4": 4}

MAX_EVENTS = 2000
MAX_RANKING_ROWS = 20000
MAX_TOTAL_ROWS = 500000
MAX_STOCK_ID_LEN = 64

_EVENT_KEYS = frozenset(("date", "ranking"))
_ROW_KEYS = frozenset(("stock_id", "score"))
_DIGITS = frozenset("0123456789")

# Fixed, generic error messages. Supplied values are never echoed.
ERR_POLICY = "policy must be exactly 'direct2' or 'buffer2_hold4'"
ERR_EVENTS = "events must be a non-empty list of at most 2000 events"
ERR_EVENT = "each event must be a dict with exactly the keys 'date' and 'ranking'"
ERR_DATE = "event date must be a canonical YYYY-MM-DD calendar date string"
ERR_DATE_ORDER = "event dates must be unique and strictly ascending"
ERR_RANKING = "ranking must be a list"
ERR_RANKING_LEN = "ranking must be empty or contain at least two rows"
ERR_RANKING_CAP = "ranking exceeds the per-event row cap"
ERR_TOTAL_CAP = "total ranking rows exceed the cap"
ERR_ROW = "each ranking row must be a dict with exactly the keys 'stock_id' and 'score'"
ERR_STOCK_ID = (
    "stock_id must be a str that is non-empty after stripping, "
    "at most 64 characters and without NUL"
)
ERR_STOCK_DUP = "stock_id must be unique within an event"
ERR_SCORE = "score must be a finite builtin float exactly representable as float32"
ERR_ORDER = "ranking must be ordered by score descending then stock_id ascending"

NOTES = [
    "Research-only proposal: this is a signal membership state machine, "
    "not a trading, execution or backtest result.",
    "All state is synthetic: targets are proposed memberships derived only "
    "from the supplied rankings.",
    "Ranking rows are treated as labels; their presence does not establish "
    "point-in-time availability or tradability.",
    "A no_signal (empty ranking) date keeps the previous proposed targets; "
    "this hold is a proposal, not a claim that the position could be held.",
    "An incumbent missing from the eligible ranking is exited from the "
    "proposed targets; exits are not executions and may be untradable.",
    "Both policies use exactly two slots with stock_id tie-breaking, which "
    "deliberately changes the legacy rule of selecting every score >= the "
    "second-highest score; they are not equivalent to the legacy policy.",
    "set_changes, entered_memberships and exited_memberships count "
    "membership events only; they are not turnover, dollars, shares, "
    "costs or profit.",
]


class MembershipError(ValueError):
    """Raised for any invalid input. Messages are fixed and generic."""


def _is_canonical_date(value):
    if type(value) is not str or len(value) != 10:
        return False
    if value[4] != "-" or value[7] != "-":
        return False
    digits = value[0:4] + value[5:7] + value[8:10]
    for ch in digits:
        if ch not in _DIGITS:
            return False
    try:
        parsed = datetime.date(int(value[0:4]), int(value[5:7]), int(value[8:10]))
    except ValueError:
        return False
    return parsed.isoformat() == value


def _is_valid_stock_id(value):
    if type(value) is not str:
        return False
    if len(value) > MAX_STOCK_ID_LEN:
        return False
    if "\x00" in value:
        return False
    return value.strip() != ""


def _is_valid_score(value):
    if type(value) is not float:
        return False
    if not math.isfinite(value):
        return False
    try:
        packed = struct.pack("<f", value)
    except (OverflowError, struct.error):
        return False
    return struct.unpack("<f", packed)[0] == value


def _validate(events, policy):
    """Validate the whole input and return an internal immutable copy.

    Returns a list of (date, tuple_of_(stock_id, score)) tuples.
    """
    if type(policy) is not str or policy not in POLICY_HOLD_RANK:
        raise MembershipError(ERR_POLICY)
    if type(events) is not list or not events or len(events) > MAX_EVENTS:
        raise MembershipError(ERR_EVENTS)

    # Pass 1: event structure, dates, ranking containers and caps.
    total_rows = 0
    previous_date = None
    for event in events:
        if type(event) is not dict or set(event.keys()) != _EVENT_KEYS:
            raise MembershipError(ERR_EVENT)
        date = event["date"]
        if not _is_canonical_date(date):
            raise MembershipError(ERR_DATE)
        if previous_date is not None and not date > previous_date:
            raise MembershipError(ERR_DATE_ORDER)
        previous_date = date
        ranking = event["ranking"]
        if type(ranking) is not list:
            raise MembershipError(ERR_RANKING)
        if len(ranking) == 1:
            raise MembershipError(ERR_RANKING_LEN)
        if len(ranking) > MAX_RANKING_ROWS:
            raise MembershipError(ERR_RANKING_CAP)
        total_rows += len(ranking)
        if total_rows > MAX_TOTAL_ROWS:
            raise MembershipError(ERR_TOTAL_CAP)

    # Pass 2: every row of every event, including future events.
    validated = []
    for event in events:
        rows = []
        seen = set()
        prev_id = None
        prev_score = None
        for row in event["ranking"]:
            if type(row) is not dict or set(row.keys()) != _ROW_KEYS:
                raise MembershipError(ERR_ROW)
            stock_id = row["stock_id"]
            score = row["score"]
            if not _is_valid_stock_id(stock_id):
                raise MembershipError(ERR_STOCK_ID)
            if not _is_valid_score(score):
                raise MembershipError(ERR_SCORE)
            if stock_id in seen:
                raise MembershipError(ERR_STOCK_DUP)
            seen.add(stock_id)
            if prev_id is not None:
                if score > prev_score or (score == prev_score and not prev_id < stock_id):
                    raise MembershipError(ERR_ORDER)
            prev_id = stock_id
            prev_score = score
            rows.append((stock_id, score))
        validated.append((event["date"], tuple(rows)))
    return validated


def _select(policy, previous, ids, rank):
    if policy == "direct2":
        return list(ids[:SLOTS])
    hold_rank = POLICY_HOLD_RANK[policy]
    retained = [sid for sid in previous if sid in rank and rank[sid] < hold_rank]
    retained_set = set(retained)
    need = SLOTS - len(retained)
    fill = [sid for sid in ids[:SLOTS] if sid not in retained_set][:need]
    target = retained + fill
    target.sort(key=lambda sid: rank[sid])
    return target


def simulate_membership(events, policy):
    """Simulate proposed fixed two-slot target memberships.

    The whole input is validated before any simulation. The returned dict
    contains only fresh builtin dict/list/str/int/bool values.
    """
    validated = _validate(events, policy)

    previous = []
    rows_out = []
    ranked_count = 0
    no_signal_count = 0
    set_changes = 0
    entered_total = 0
    exited_total = 0
    legacy_expanded = 0

    for date, rows in validated:
        if not rows:
            no_signal_count += 1
            rows_out.append({
                "date": date,
                "signal_status": "no_signal",
                "eligible_count": 0,
                "target_stock_ids": list(previous),
                "retained_stock_ids": list(previous),
                "entered_stock_ids": [],
                "exited_stock_ids": [],
                "changed": False,
                "slot_count": len(previous),
                "legacy_top2_with_ties_stock_ids": [],
            })
            continue

        ranked_count += 1
        ids = [sid for sid, _ in rows]
        rank = {sid: index for index, sid in enumerate(ids)}
        target = _select(policy, previous, ids, rank)

        previous_set = set(previous)
        target_set = set(target)
        retained = [sid for sid in target if sid in previous_set]
        entered = sorted(target_set - previous_set)
        exited = sorted(previous_set - target_set)
        changed = target_set != previous_set

        second_score = rows[1][1]
        legacy = [sid for sid, score in rows if score >= second_score]
        if len(legacy) > SLOTS:
            legacy_expanded += 1

        if changed:
            set_changes += 1
        entered_total += len(entered)
        exited_total += len(exited)

        rows_out.append({
            "date": date,
            "signal_status": "ranked",
            "eligible_count": len(rows),
            "target_stock_ids": list(target),
            "retained_stock_ids": retained,
            "entered_stock_ids": entered,
            "exited_stock_ids": exited,
            "changed": changed,
            "slot_count": len(target),
            "legacy_top2_with_ties_stock_ids": legacy,
        })
        previous = list(target)

    return {
        "schema": SCHEMA,
        "profile": PROFILE,
        "policy": policy,
        "slots": SLOTS,
        "hold_rank": POLICY_HOLD_RANK[policy],
        "rows": rows_out,
        "totals": {
            "observations": len(validated),
            "ranked_observations": ranked_count,
            "no_signal_observations": no_signal_count,
            "set_changes": set_changes,
            "entered_memberships": entered_total,
            "exited_memberships": exited_total,
            "legacy_tie_expanded_observations": legacy_expanded,
        },
        "claims": {
            "point_in_time_verified": False,
            "execution_simulated": False,
            "actual_turnover_computed": False,
            "returns_or_costs_computed": False,
        },
        "notes": list(NOTES),
    }
