"""Unit tests for membership.py (stdlib unittest only).

Run with:  python -m unittest test_membership
Expected values below are hand-derived state transitions, not outputs of a
helper re-run against itself.
"""

import copy
import datetime
import json
import struct
import unittest
from unittest import mock

import membership
from membership import MembershipError, simulate_membership

POLICIES = ("direct2", "buffer2_hold4")


def rk(*ids):
    """Ranking with strictly descending float32-exact scores n, n-1, ..., 1."""
    n = len(ids)
    return [{"stock_id": sid, "score": float(n - i)} for i, sid in enumerate(ids)]


def ev(date, ranking):
    return {"date": date, "ranking": ranking}


def hand_sequence():
    return [
        ev("2024-01-05", rk("A", "B", "C", "D")),
        ev("2024-01-12", rk("C", "D", "A", "B")),
        ev("2024-01-19", rk("C", "D", "E", "A", "B")),
        ev("2024-01-26", rk("E", "D", "C", "A", "B")),
        ev("2024-02-02", []),
        ev("2024-02-09", rk("F", "G", "E", "D", "A", "C")),
    ]


def col(result, key):
    return [row[key] for row in result["rows"]]


def dates(n, start=datetime.date(2024, 1, 1)):
    return [(start + datetime.timedelta(days=i)).isoformat() for i in range(n)]


class HandSequenceTests(unittest.TestCase):
    def test_direct2_hand_transitions(self):
        r = simulate_membership(hand_sequence(), "direct2")
        self.assertEqual(col(r, "target_stock_ids"), [
            ["A", "B"], ["C", "D"], ["C", "D"], ["E", "D"], ["E", "D"], ["F", "G"],
        ])
        self.assertEqual(col(r, "retained_stock_ids"), [
            [], [], ["C", "D"], ["D"], ["E", "D"], [],
        ])
        self.assertEqual(col(r, "entered_stock_ids"), [
            ["A", "B"], ["C", "D"], [], ["E"], [], ["F", "G"],
        ])
        self.assertEqual(col(r, "exited_stock_ids"), [
            [], ["A", "B"], [], ["C"], [], ["D", "E"],
        ])
        self.assertEqual(col(r, "changed"), [True, True, False, True, False, True])
        self.assertEqual(col(r, "signal_status"),
                         ["ranked"] * 4 + ["no_signal", "ranked"])
        self.assertEqual(col(r, "eligible_count"), [4, 4, 5, 5, 0, 6])
        self.assertEqual(col(r, "slot_count"), [2] * 6)
        self.assertEqual(r["hold_rank"], 2)
        self.assertEqual(r["totals"], {
            "observations": 6,
            "ranked_observations": 5,
            "no_signal_observations": 1,
            "set_changes": 4,
            "entered_memberships": 7,
            "exited_memberships": 5,
            "legacy_tie_expanded_observations": 0,
        })

    def test_buffer2_hold4_hand_transitions(self):
        r = simulate_membership(hand_sequence(), "buffer2_hold4")
        self.assertEqual(col(r, "target_stock_ids"), [
            ["A", "B"], ["A", "B"], ["C", "A"], ["C", "A"], ["C", "A"], ["F", "G"],
        ])
        self.assertEqual(col(r, "retained_stock_ids"), [
            [], ["A", "B"], ["A"], ["C", "A"], ["C", "A"], [],
        ])
        self.assertEqual(col(r, "entered_stock_ids"), [
            ["A", "B"], [], ["C"], [], [], ["F", "G"],
        ])
        self.assertEqual(col(r, "exited_stock_ids"), [
            [], [], ["B"], [], [], ["A", "C"],
        ])
        self.assertEqual(col(r, "changed"), [True, False, True, False, False, True])
        self.assertEqual(col(r, "slot_count"), [2] * 6)
        self.assertEqual(r["hold_rank"], 4)
        self.assertEqual(r["totals"], {
            "observations": 6,
            "ranked_observations": 5,
            "no_signal_observations": 1,
            "set_changes": 3,
            "entered_memberships": 5,
            "exited_memberships": 3,
            "legacy_tie_expanded_observations": 0,
        })

    def test_result_envelope(self):
        for policy in POLICIES:
            r = simulate_membership(hand_sequence(), policy)
            self.assertEqual(set(r), {"schema", "profile", "policy", "slots",
                                      "hold_rank", "rows", "totals", "claims", "notes"})
            self.assertEqual(r["schema"], "membership-policy/1")
            self.assertEqual(r["profile"], "signal_membership_only")
            self.assertEqual(r["policy"], policy)
            self.assertEqual(r["slots"], 2)
            self.assertEqual(r["claims"], {
                "point_in_time_verified": False,
                "execution_simulated": False,
                "actual_turnover_computed": False,
                "returns_or_costs_computed": False,
            })
            self.assertIsInstance(r["notes"], list)
            self.assertTrue(r["notes"])
            for note in r["notes"]:
                self.assertIs(type(note), str)
            for row in r["rows"]:
                self.assertEqual(set(row), {
                    "date", "signal_status", "eligible_count", "target_stock_ids",
                    "retained_stock_ids", "entered_stock_ids", "exited_stock_ids",
                    "changed", "slot_count", "legacy_top2_with_ties_stock_ids",
                })

    def test_strict_json_round_trip(self):
        for policy in POLICIES:
            r = simulate_membership(hand_sequence(), policy)
            text = json.dumps(r, allow_nan=False)
            self.assertEqual(json.loads(text), r)


class SemanticsTests(unittest.TestCase):
    def test_rank_order_only_change_is_not_a_change(self):
        events = [ev("2024-01-01", rk("A", "B", "C")),
                  ev("2024-01-02", rk("B", "A", "C"))]
        for policy in POLICIES:
            row = simulate_membership(events, policy)["rows"][1]
            self.assertEqual(row["target_stock_ids"], ["B", "A"])
            self.assertEqual(row["retained_stock_ids"], ["B", "A"])
            self.assertEqual(row["entered_stock_ids"], [])
            self.assertEqual(row["exited_stock_ids"], [])
            self.assertFalse(row["changed"])

    def test_buffer_does_not_admit_rank3_or_rank4_newcomers(self):
        # Prev A,B. Now B at rank 0 kept, A absent; fill must come from top-2.
        events = [ev("2024-01-01", rk("A", "B", "C")),
                  ev("2024-01-02", rk("X", "Y", "B", "Z"))]
        row = simulate_membership(events, "buffer2_hold4")["rows"][1]
        self.assertEqual(row["target_stock_ids"], ["X", "B"])
        self.assertEqual(row["entered_stock_ids"], ["X"])
        self.assertEqual(row["exited_stock_ids"], ["A"])

    def test_incumbent_absent_from_eligible_is_exited(self):
        events = [ev("2024-01-01", rk("A", "B", "C")),
                  ev("2024-01-02", rk("B", "C", "D"))]
        buf = simulate_membership(events, "buffer2_hold4")["rows"][1]
        self.assertEqual(buf["target_stock_ids"], ["B", "C"])
        self.assertEqual(buf["retained_stock_ids"], ["B"])
        self.assertEqual(buf["entered_stock_ids"], ["C"])
        self.assertEqual(buf["exited_stock_ids"], ["A"])
        # Both incumbents absent: buffer replaces both even though rank cap is 4.
        events2 = [ev("2024-01-01", rk("A", "B")),
                   ev("2024-01-02", rk("C", "D", "E", "F"))]
        buf2 = simulate_membership(events2, "buffer2_hold4")["rows"][1]
        self.assertEqual(buf2["target_stock_ids"], ["C", "D"])
        self.assertEqual(buf2["exited_stock_ids"], ["A", "B"])

    def test_two_row_ranking_buffer(self):
        events = [ev("2024-01-01", rk("A", "B", "C", "D")),
                  ev("2024-01-02", rk("D", "A"))]
        row = simulate_membership(events, "buffer2_hold4")["rows"][1]
        self.assertEqual(row["target_stock_ids"], ["D", "A"])
        self.assertEqual(row["exited_stock_ids"], ["B"])
        self.assertEqual(row["slot_count"], 2)

    def test_first_event_empty_stays_empty(self):
        events = [ev("2024-01-01", []), ev("2024-01-02", []),
                  ev("2024-01-03", rk("A", "B"))]
        for policy in POLICIES:
            r = simulate_membership(events, policy)
            for row in r["rows"][:2]:
                self.assertEqual(row["signal_status"], "no_signal")
                self.assertEqual(row["target_stock_ids"], [])
                self.assertEqual(row["retained_stock_ids"], [])
                self.assertEqual(row["slot_count"], 0)
                self.assertEqual(row["eligible_count"], 0)
                self.assertFalse(row["changed"])
                self.assertEqual(row["legacy_top2_with_ties_stock_ids"], [])
            self.assertEqual(r["rows"][2]["target_stock_ids"], ["A", "B"])
            self.assertTrue(r["rows"][2]["changed"])
            self.assertEqual(r["totals"]["set_changes"], 1)
            self.assertEqual(r["totals"]["entered_memberships"], 2)
            self.assertEqual(r["totals"]["no_signal_observations"], 2)

    def test_consecutive_delayed_no_signal_holds_previous_order(self):
        events = [ev("2024-01-01", rk("B", "A", "C")),
                  ev("2024-01-02", []), ev("2024-01-03", []), ev("2024-01-04", []),
                  ev("2024-01-05", rk("C", "D", "B", "A"))]
        for policy in POLICIES:
            r = simulate_membership(events, policy)
            for row in r["rows"][1:4]:
                self.assertEqual(row["target_stock_ids"], ["B", "A"])
                self.assertEqual(row["retained_stock_ids"], ["B", "A"])
                self.assertEqual(row["entered_stock_ids"], [])
                self.assertEqual(row["exited_stock_ids"], [])
                self.assertFalse(row["changed"])
                self.assertEqual(row["slot_count"], 2)
            last = r["rows"][4]
            if policy == "direct2":
                self.assertEqual(last["target_stock_ids"], ["C", "D"])
                self.assertEqual(last["exited_stock_ids"], ["A", "B"])
            else:
                self.assertEqual(last["target_stock_ids"], ["B", "A"])
                self.assertFalse(last["changed"])
            self.assertEqual(r["totals"]["no_signal_observations"], 3)

    def test_ties_use_stock_id_order_and_legacy_diagnostic(self):
        ranking = [{"stock_id": "A", "score": 5.0}, {"stock_id": "B", "score": 5.0},
                   {"stock_id": "C", "score": 5.0}, {"stock_id": "D", "score": 3.0}]
        for policy in POLICIES:
            r = simulate_membership([ev("2024-01-01", ranking)], policy)
            row = r["rows"][0]
            self.assertEqual(row["target_stock_ids"], ["A", "B"])
            self.assertEqual(row["slot_count"], 2)
            self.assertEqual(row["legacy_top2_with_ties_stock_ids"], ["A", "B", "C"])
            self.assertEqual(r["totals"]["legacy_tie_expanded_observations"], 1)
            self.assertEqual(r["totals"]["entered_memberships"], 2)

    def test_legacy_tie_on_second_score_only(self):
        ranking = [{"stock_id": "Z", "score": 6.0}, {"stock_id": "B", "score": 5.0},
                   {"stock_id": "C", "score": 5.0}, {"stock_id": "D", "score": 5.0},
                   {"stock_id": "E", "score": 4.0}]
        r = simulate_membership([ev("2024-01-01", ranking), ev("2024-01-02", [])],
                                "direct2")
        self.assertEqual(r["rows"][0]["target_stock_ids"], ["Z", "B"])
        self.assertEqual(r["rows"][0]["legacy_top2_with_ties_stock_ids"],
                         ["Z", "B", "C", "D"])
        self.assertEqual(r["rows"][1]["legacy_top2_with_ties_stock_ids"], [])
        self.assertEqual(r["totals"]["legacy_tie_expanded_observations"], 1)

    def test_no_legacy_expansion_when_strict(self):
        r = simulate_membership([ev("2024-01-01", rk("A", "B", "C"))], "direct2")
        self.assertEqual(r["rows"][0]["legacy_top2_with_ties_stock_ids"], ["A", "B"])
        self.assertEqual(r["totals"]["legacy_tie_expanded_observations"], 0)

    def test_zero_negative_and_extreme_float32_scores(self):
        f32_max = struct.unpack("<f", struct.pack("<f", 3.4028234663852886e38))[0]
        f32_min_sub = struct.unpack("<f", struct.pack("<f", 1.401298464324817e-45))[0]
        ranking = [
            {"stock_id": "MAX", "score": f32_max},
            {"stock_id": "SUB", "score": f32_min_sub},
            {"stock_id": "P0", "score": 0.0},
            {"stock_id": "Q0", "score": -0.0},  # equal to 0.0 -> stock_id order
            {"stock_id": "NEG", "score": -0.5},
            {"stock_id": "LOW", "score": -f32_max},
        ]
        for policy in POLICIES:
            r = simulate_membership([ev("2024-01-01", ranking)], policy)
            self.assertEqual(r["rows"][0]["target_stock_ids"], ["MAX", "SUB"])
            self.assertEqual(r["rows"][0]["eligible_count"], 6)
        neg_top = [{"stock_id": "A", "score": -1.0}, {"stock_id": "B", "score": -2.0}]
        r = simulate_membership([ev("2024-01-01", neg_top)], "direct2")
        self.assertEqual(r["rows"][0]["target_stock_ids"], ["A", "B"])
        zeros = [{"stock_id": "A", "score": -0.0}, {"stock_id": "B", "score": 0.0}]
        r = simulate_membership([ev("2024-01-01", zeros)], "direct2")
        self.assertEqual(r["rows"][0]["legacy_top2_with_ties_stock_ids"], ["A", "B"])

    def test_stock_id_retains_original_text(self):
        ranking = [{"stock_id": " 2330 ", "score": 2.0},
                   {"stock_id": "台積電", "score": 1.0}]
        r = simulate_membership([ev("2024-01-01", ranking)], "direct2")
        self.assertEqual(r["rows"][0]["target_stock_ids"], [" 2330 ", "台積電"])

    def test_policy_invariants_on_same_input(self):
        events = hand_sequence()
        results = {p: simulate_membership(events, p) for p in POLICIES}
        for p, r in results.items():
            for row in r["rows"]:
                if row["signal_status"] == "ranked":
                    self.assertEqual(row["slot_count"], 2)
                    self.assertEqual(len(set(row["target_stock_ids"])), 2)
            self.assertEqual(r["totals"]["observations"], 6)
            self.assertEqual(r["totals"]["ranked_observations"], 5)
            self.assertEqual(col(r, "legacy_top2_with_ties_stock_ids"),
                             col(results["direct2"], "legacy_top2_with_ties_stock_ids"))
            self.assertEqual(col(r, "date"), [e["date"] for e in events])
        # First ranked signal from empty state is identical across policies.
        self.assertEqual(results["direct2"]["rows"][0],
                         results["buffer2_hold4"]["rows"][0])


class PurityTests(unittest.TestCase):
    def test_input_not_mutated(self):
        events = hand_sequence()
        snapshot = copy.deepcopy(events)
        for policy in POLICIES:
            simulate_membership(events, policy)
        self.assertEqual(events, snapshot)

    def test_output_has_no_aliases(self):
        events = hand_sequence()
        input_lists = {id(e["ranking"]) for e in events} | {id(events)}
        r = simulate_membership(events, "buffer2_hold4")
        seen = set()
        containers = [r["rows"], r["totals"], r["claims"], r["notes"]]
        for row in r["rows"]:
            containers.append(row)
            for key in ("target_stock_ids", "retained_stock_ids", "entered_stock_ids",
                        "exited_stock_ids", "legacy_top2_with_ties_stock_ids"):
                containers.append(row[key])
        for obj in containers:
            self.assertNotIn(id(obj), seen)
            self.assertNotIn(id(obj), input_lists)
            seen.add(id(obj))
        # Mutating the output must not affect a later call or module notes.
        r["rows"][1]["target_stock_ids"].append("ZZZ")
        r["rows"][3]["retained_stock_ids"].clear()
        r["notes"].clear()
        again = simulate_membership(events, "buffer2_hold4")
        self.assertEqual(again["rows"][1]["target_stock_ids"], ["A", "B"])
        self.assertEqual(again["rows"][3]["retained_stock_ids"], ["C", "A"])
        self.assertTrue(again["notes"])

    def test_mutating_input_after_call_does_not_change_output(self):
        events = hand_sequence()
        r = simulate_membership(events, "direct2")
        events[0]["ranking"][0]["stock_id"] = "MUTATED"
        events[0]["date"] = "1999-01-01"
        self.assertEqual(r["rows"][0]["target_stock_ids"], ["A", "B"])
        self.assertEqual(r["rows"][0]["date"], "2024-01-05")

    def test_deterministic(self):
        for policy in POLICIES:
            self.assertEqual(simulate_membership(hand_sequence(), policy),
                             simulate_membership(hand_sequence(), policy))

    def test_prefix_invariance_under_valid_future_append(self):
        full = hand_sequence() + [ev("2024-02-16", rk("A", "B", "F", "G")),
                                  ev("2024-02-23", [])]
        for policy in POLICIES:
            full_rows = simulate_membership(full, policy)["rows"]
            for k in range(1, len(full) + 1):
                prefix_rows = simulate_membership(full[:k], policy)["rows"]
                self.assertEqual(prefix_rows, full_rows[:k])

    def test_invalid_future_event_rejects_whole_input(self):
        bad_tails = [
            (ev("2024-03-01", [{"stock_id": "A", "score": 0.1},
                               {"stock_id": "B", "score": 0.0}]), membership.ERR_SCORE),
            (ev("2024-02-09", []), membership.ERR_DATE_ORDER),
            (ev("2024-03-01", rk("A")), membership.ERR_RANKING_LEN),
            (ev("2024-03-01", [{"stock_id": "A", "score": 1.0},
                               {"stock_id": "B", "score": 2.0}]), membership.ERR_ORDER),
            (ev("2024-03-01", [{"stock_id": "A", "score": 2.0},
                               {"stock_id": "A", "score": 1.0}]), membership.ERR_STOCK_DUP),
        ]
        for tail, message in bad_tails:
            events = hand_sequence() + [tail]
            for policy in POLICIES:
                with self.assertRaises(MembershipError) as ctx:
                    simulate_membership(events, policy)
                self.assertEqual(str(ctx.exception), message)


class ValidationTests(unittest.TestCase):
    def assertRejects(self, events, policy="direct2", message=None):
        with self.assertRaises(MembershipError) as ctx:
            simulate_membership(events, policy)
        self.assertIsInstance(ctx.exception, ValueError)
        if message is not None:
            self.assertEqual(str(ctx.exception), message)
        return ctx.exception

    def test_policy_values(self):
        class S(str):
            pass
        good = [ev("2024-01-01", rk("A", "B"))]
        for bad in ["Direct2", "direct2 ", "buffer2", "buffer2_hold3", "", None, 2,
                    S("direct2"), {"name": "direct2"}, ("direct2",), b"direct2"]:
            self.assertRejects(good, bad, membership.ERR_POLICY)

    def test_events_container(self):
        class L(list):
            pass
        for bad in [None, [], (), {}, "x", L([ev("2024-01-01", [])]),
                    tuple([ev("2024-01-01", [])])]:
            self.assertRejects(bad, message=membership.ERR_EVENTS)

    def test_event_count_cap(self):
        ok = [ev(d, []) for d in dates(2000)]
        self.assertEqual(simulate_membership(ok, "direct2")["totals"]["observations"], 2000)
        too_many = [ev(d, []) for d in dates(2001)]
        self.assertRejects(too_many, message=membership.ERR_EVENTS)

    def test_event_shape(self):
        class D(dict):
            pass
        for bad in [None, [], "e", {"date": "2024-01-01"},
                    {"ranking": []},
                    {"date": "2024-01-01", "ranking": [], "extra": 1},
                    {"Date": "2024-01-01", "ranking": []},
                    D(date="2024-01-01", ranking=[])]:
            self.assertRejects([bad], message=membership.ERR_EVENT)

    def test_date_format_and_bounds(self):
        class S(str):
            pass
        for bad in ["2024-1-01", "2024/01/01", "20240101", "2024-01-01T00:00",
                    " 2024-01-01", "2024-02-30", "2023-02-29", "2024-13-01",
                    "2024-00-10", "2024-01-00", "2024-04-31", "0000-01-01",
                    "２０２４-01-01", "2024-01-0١", None, 20240101,
                    datetime.date(2024, 1, 1), S("2024-01-01"), b"2024-01-01"]:
            self.assertRejects([ev(bad, [])], message=membership.ERR_DATE)
        for good in ["0001-01-01", "9999-12-31", "2024-02-29", "2000-02-29"]:
            r = simulate_membership([ev(good, [])], "direct2")
            self.assertEqual(r["rows"][0]["date"], good)

    def test_date_order(self):
        self.assertRejects([ev("2024-01-02", []), ev("2024-01-01", [])],
                           message=membership.ERR_DATE_ORDER)
        self.assertRejects([ev("2024-01-01", []), ev("2024-01-01", [])],
                           message=membership.ERR_DATE_ORDER)
        self.assertRejects([ev("2024-01-01", []), ev("2024-01-03", []),
                            ev("2024-01-02", [])], message=membership.ERR_DATE_ORDER)

    def test_ranking_container_and_length(self):
        for bad in [None, (), {}, "AB", tuple(rk("A", "B"))]:
            self.assertRejects([ev("2024-01-01", bad)], message=membership.ERR_RANKING)
        self.assertRejects([ev("2024-01-01", rk("A"))], message=membership.ERR_RANKING_LEN)

    def test_ranking_row_cap(self):
        ids = ["S%05d" % i for i in range(20001)]
        at_cap = [{"stock_id": sid, "score": 1.0} for sid in ids[:20000]]
        r = simulate_membership([ev("2024-01-01", at_cap)], "buffer2_hold4")
        self.assertEqual(r["rows"][0]["target_stock_ids"], ["S00000", "S00001"])
        self.assertEqual(r["rows"][0]["eligible_count"], 20000)
        over = [{"stock_id": sid, "score": 1.0} for sid in ids]
        self.assertRejects([ev("2024-01-01", over)], message=membership.ERR_RANKING_CAP)

    def test_total_row_cap(self):
        shared = [{"stock_id": "S%05d" % i, "score": 1.0} for i in range(20000)]
        events = [ev(d, shared) for d in dates(26)]  # 520000 rows
        self.assertRejects(events, message=membership.ERR_TOTAL_CAP)
        # Exact boundary semantics with a patched (smaller) cap.
        with mock.patch.object(membership, "MAX_TOTAL_ROWS", 4):
            ok = [ev("2024-01-01", rk("A", "B")), ev("2024-01-02", rk("A", "B"))]
            self.assertEqual(simulate_membership(ok, "direct2")["totals"]["observations"], 2)
            over = ok + [ev("2024-01-03", rk("A", "B"))]
            self.assertRejects(over, message=membership.ERR_TOTAL_CAP)

    def test_row_shape(self):
        class D(dict):
            pass
        for bad in [None, ["A", 1.0], ("A", 1.0), {"stock_id": "A"}, {"score": 1.0},
                    {"stock_id": "A", "score": 1.0, "x": 0},
                    {"id": "A", "score": 1.0}, D(stock_id="A", score=1.0)]:
            ranking = [{"stock_id": "Z", "score": 9.0}, bad]
            self.assertRejects([ev("2024-01-01", ranking)], message=membership.ERR_ROW)

    def test_stock_id_values(self):
        class S(str):
            pass
        for bad in ["", " ", "\t\n", "A\x00", "X" * 65, None, 2330, b"2330",
                    S("2330"), ["A"]]:
            ranking = [{"stock_id": bad, "score": 2.0}, {"stock_id": "~", "score": 1.0}]
            self.assertRejects([ev("2024-01-01", ranking)], message=membership.ERR_STOCK_ID)
        ok = [{"stock_id": "X" * 64, "score": 2.0}, {"stock_id": "Y", "score": 1.0}]
        r = simulate_membership([ev("2024-01-01", ok)], "direct2")
        self.assertEqual(r["rows"][0]["target_stock_ids"], ["X" * 64, "Y"])

    def test_duplicate_stock_id(self):
        ranking = [{"stock_id": "A", "score": 3.0}, {"stock_id": "B", "score": 2.0},
                   {"stock_id": "A", "score": 1.0}]
        self.assertRejects([ev("2024-01-01", ranking)], message=membership.ERR_STOCK_DUP)
        # Same id across different events is fine.
        r = simulate_membership([ev("2024-01-01", rk("A", "B")),
                                 ev("2024-01-02", rk("A", "B"))], "direct2")
        self.assertFalse(r["rows"][1]["changed"])

    def test_score_values(self):
        class F(float):
            pass
        for bad in [1, 0, True, False, None, "1.0", F(1.0), 0.1, 1e-50,
                    float("nan"), float("inf"), float("-inf"), 1e39, -1e39,
                    3.4028235677973366e38, 1.0 + 2 ** -30]:
            ranking = [{"stock_id": "A", "score": bad}, {"stock_id": "B", "score": -100.0}]
            self.assertRejects([ev("2024-01-01", ranking)], message=membership.ERR_SCORE)

    def test_order_must_be_exact(self):
        cases = [
            [{"stock_id": "A", "score": 1.0}, {"stock_id": "B", "score": 2.0}],
            [{"stock_id": "B", "score": 1.0}, {"stock_id": "A", "score": 1.0}],
            [{"stock_id": "B", "score": 0.0}, {"stock_id": "A", "score": -0.0}],
            [{"stock_id": "A", "score": 3.0}, {"stock_id": "C", "score": 2.0},
             {"stock_id": "B", "score": 2.0}],
            [{"stock_id": "a", "score": 1.0}, {"stock_id": "B", "score": 1.0}],
        ]
        for ranking in cases:
            self.assertRejects([ev("2024-01-01", ranking)], message=membership.ERR_ORDER)

    def test_messages_never_echo_values(self):
        secret = "SECRET_VALUE_9f3c"
        probes = [
            ([ev(secret, [])], "direct2"),
            ([ev("2024-01-01", [{"stock_id": secret + "\x00", "score": 1.0},
                                {"stock_id": "Z", "score": 0.0}])], "direct2"),
            ([ev("2024-01-01", [{"stock_id": secret, "score": secret},
                                {"stock_id": "Z", "score": 0.0}])], "direct2"),
            ([ev("2024-01-01", [{"stock_id": secret, "score": 1.0},
                                {"stock_id": secret, "score": 0.0}])], "direct2"),
            ([ev("2024-01-01", [])], secret),
            ([{"date": "2024-01-01", "ranking": [], secret: 1}], "direct2"),
        ]
        for events, policy in probes:
            exc = self.assertRejects(events, policy)
            self.assertNotIn(secret, str(exc))
            self.assertNotIn(secret, repr(exc))

    def test_validation_happens_before_simulation(self):
        # A bad final event must reject even though earlier events are valid
        # and would already have produced rows.
        events = hand_sequence() + [ev("2024-03-01", [{"stock_id": "A", "score": 1},
                                                      {"stock_id": "B", "score": 0.0}])]
        self.assertRejects(events, "buffer2_hold4", membership.ERR_SCORE)


if __name__ == "__main__":
    unittest.main()
