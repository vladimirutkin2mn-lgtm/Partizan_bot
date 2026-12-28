from datetime import UTC, datetime, timedelta
from unittest import TestCase
from zoneinfo import ZoneInfo

from app.telegram_search_experiment import (
    Community,
    Observation,
    Plan,
    Requests,
    TargetAction,
    compare,
    schedule,
)

START = datetime(2030, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
CAPS = Requests(native=2, similar=0, tgstat=1, paid=0, web=1)
PLAN = Plan(scope="c" * 64, objective="NEW_COMMUNITIES", seed=1, start=START, pairs=1,
            minutes=60, caps=CAPS, budget_usd_cents=7, attribution_minutes=0)


def receipt(window, **kwargs):
    return Observation(window=window, **{"requests": CAPS, "billed_usd_cents": 7, **kwargs})


def community(peer, **kwargs):
    return Community(peer=peer, **{
        "kind": "channels", "first_address": START, "first_registration": START, "eligible_at": START,
        **kwargs,
    })


class SwitchbackTest(TestCase):
    def test_fixed_randomization_one_arm_per_window_even_across_clock_change(self):
        local = datetime(2030, 10, 27, 1, tzinfo=ZoneInfo("Europe/Berlin"))
        plan = PLAN.model_copy(update={"pairs": 8, "start": local})
        slots = schedule(plan)
        self.assertEqual(schedule(plan), slots)
        self.assertEqual(len(slots), 16)
        self.assertEqual({a.arm + b.arm for a, b in zip(slots[::2], slots[1::2], strict=True)}, {"AB", "BA"})
        for i, window in enumerate(slots):
            self.assertEqual(window.start, local.astimezone(UTC) + i * HOUR)
            self.assertEqual(window.end - window.start, HOUR)
            self.assertEqual(window.plan, plan)

    def test_final_pairs_exclude_old_registry_and_carried_reserve_across_arms(self):
        plan = PLAN.model_copy(update={"pairs": 2})
        first, second, third, fourth = schedule(plan)
        old = community(9, first_address=START - HOUR, first_registration=START - HOUR)
        carry = community(3, first_registration=second.start, eligible_at=second.start)
        fresh = community(
            4, first_address=third.start, first_registration=third.start, eligible_at=third.start,
        )
        rows = (
            receipt(first, communities=(old, community(1), community(1), community(2, kind="groups"))),
            receipt(second, communities=(community(1, eligible_at=second.start), carry)),
            receipt(third, communities=(fresh,)),
            receipt(fourth, communities=()),
        )
        result = compare(plan, rows[::-1], as_of=fourth.end)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["pair_deltas"], [-2, -1])
        self.assertEqual(result["delta_b_minus_a"], -3)
        self.assertEqual(result["A"]["channels"], 2)
        self.assertEqual(result["A"]["groups"], 1)
        self.assertEqual(result["B"]["outcome"], 0)
        self.assertEqual(result["B"]["carried_addresses"], 1)
        self.assertEqual(result["A"]["carried_addresses"], 0)
        for arm in "AB":
            self.assertEqual(result[arm]["billed_usd_cents"], 14)
            self.assertEqual(result[arm]["requests"]["tgstat"], 2)
        self.assertNotIn(plan.scope, str(result))

    def test_later_arm_cannot_claim_a_known_peer_by_changing_its_history(self):
        a, b = schedule(PLAN)
        duplicate = community(1, first_address=b.start, first_registration=b.start, eligible_at=b.start)
        rows = receipt(a, communities=(community(1),)), receipt(b, communities=(duplicate,))
        self.assertEqual(compare(PLAN, rows, as_of=b.end)["status"], "CONFLICTING_HISTORY")

    def test_bad_assignment_term_spend_and_gaps_never_create_a_difference(self):
        a, b = schedule(PLAN)
        row = receipt(a, communities=())
        other = PLAN.model_copy(update={"scope": "a" * 64})
        for bad in (
            (), (row,), (receipt(schedule(other)[1], communities=()),),
            (receipt(b, communities=(), billed_usd_cents=8),),
            (receipt(b, communities=(), requests=CAPS.model_copy(update={"web": 2})),),
            (receipt(b, communities=(), requests=None),),
            (receipt(b, communities=(), billed_usd_cents=None),),
            (receipt(b, communities=(community(1, eligible_at=b.end),)),),
            (receipt(b, communities=None),),
        ):
            result = compare(PLAN, (row, *bad), as_of=b.end)
            self.assertIsNone(result["delta_b_minus_a"])
            self.assertIsNone(result["A"])
            self.assertIsNone(result["B"])

    def test_confirmed_goal_belongs_to_publication_window_and_waits_for_full_attribution(self):
        plan = PLAN.model_copy(update={"objective": "TARGET_ACTIONS", "attribution_minutes": 120})
        a, b = schedule(plan)
        goal = TargetAction(actor="d" * 64, event="e" * 64, published_at=a.start, occurred_at=b.start)
        row = receipt(a, actions=(goal, goal))
        both = (row, receipt(b, actions=()))
        end = b.end + 2 * HOUR
        self.assertEqual(compare(plan, both, as_of=b.end)["status"], "PENDING")
        result = compare(plan, both, as_of=end)
        self.assertEqual(result["delta_b_minus_a"], -1)
        self.assertEqual(result["A"]["outcome"], 1)
        self.assertNotIn(goal.actor, str(result))
        conflict = goal.model_copy(update={"event": "f" * 64, "published_at": b.start})
        for bad in (receipt(b, communities=()), receipt(b, actions=(goal,)), receipt(b, actions=(conflict,))):
            self.assertIsNone(compare(plan, (row, bad), as_of=end)["delta_b_minus_a"])

    def test_reject_unknown_peer_naive_time_and_missing_attribution_policy(self):
        for peer in (True, 0, -1, "1", None):
            with self.assertRaises(ValueError):
                community(peer)
        with self.assertRaises(ValueError):
            Plan(**{**PLAN.model_dump(), "objective": "TARGET_ACTIONS"})
        with self.assertRaises(ValueError):
            compare(PLAN, (), as_of=datetime(2030, 1, 1))
