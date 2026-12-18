"""Acceptance tests for the homogeneous community placement quote (P1)."""

import unittest
from contextlib import ExitStack
from dataclasses import replace
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import product
from unittest.mock import patch

from app.project_growth_planner import (
    MeasurementStatus,
    PlanningRequest,
    PlanningSnapshot,
    plan,
)

D = Decimal

# These are the stated acceptance vectors, independent of the implementation.
# B / F / H: USD; C: unique new clients per action.
# Each expected tuple is (profiles, actions, price, clients, unused budget, gap).
BASE = {
    "D": 30,
    "B": "120",
    "Y": 12,
    "F": "0",
    "H": "2",
    "C": "0.2",
    "X": 1,
    "P": 90,
    "U": 40,
    "profiles": 3,
}
ACCEPTANCE_CASES = (
    ("one", {"profiles": 1}, (1, 30, D("60"), D("6"), D("60"), D("6"))),
    ("two", {"profiles": 2}, (2, 40, D("80"), D("8"), D("40"), D("4"))),
    ("third_no_gain", {}, (2, 40, D("80"), D("8"), D("40"), D("4"))),
    ("enough_supply", {"U": 75}, (2, 60, D("120"), D("12"), D("0"), D("0"))),
    ("project_cap", {"P": 30}, (1, 30, D("60"), D("6"), D("60"), D("6"))),
    ("budget_only", {"B": "55", "Y": None}, (1, 27, D("54"), D("5.4"), D("1"), None)),
    ("goal_only", {"B": None, "Y": 7}, (2, 35, D("70"), D("7"), None, D("0"))),
    ("round_goal_up", {"C": "0.3", "Y": 2}, (1, 7, D("14"), D("2.1"), D("106"), D("0"))),
    ("fixed_once", {"F": "7", "B": "50"}, (1, 21, D("49"), D("4.2"), D("1"), D("7.8"))),
    ("below_fixed", {"F": "10", "B": "9"}, (0, 0, D("0"), D("0"), D("9"), D("12"))),
    ("micros", {"H": "0.001", "B": "0.003"}, (1, 3, D("0.003"), D("0.6"), D("0"), D("11.4"))),
    ("multi_result", {"C": "1.5", "Y": 4}, (1, 3, D("6"), D("4.5"), D("114"), D("0"))),
    ("no_accounts", {"profiles": 0}, (0, 0, D("0"), D("0"), D("120"), D("12"))),
    ("no_supply", {"U": 0}, (0, 0, D("0"), D("0"), D("120"), D("12"))),
    ("zero_budget", {"B": "0"}, (0, 0, D("0"), D("0"), D("0"), D("12"))),
)


def exhaustive_expected(inputs, max_cac=None):
    """Independent small-space oracle enumerating actions rather than caps."""
    budget = None if inputs["B"] is None else Fraction(inputs["B"])
    goal = inputs["Y"]
    c = Fraction(inputs["C"])
    fixed = Fraction(inputs["F"])
    price = Fraction(inputs["H"])
    best = (0, Fraction(0), 0, 0)
    for profiles in range(inputs["profiles"] + 1):
        for actions in range(1, inputs["D"] * inputs["X"] * profiles + 1):
            result = actions * c
            cost = fixed + actions * price
            if actions > inputs["P"] or actions > inputs["U"]:
                continue
            if goal is not None and (actions - 1) * c >= goal:
                continue
            if budget is not None and cost > budget:
                continue
            if max_cac is not None and cost > result * Fraction(max_cac):
                continue
            # Maximize clients, then minimize cost, then occupied profiles.
            best = max(best, (result, -cost, -profiles, actions))
    result, negative_cost, negative_profiles, actions = best
    cost = -negative_cost
    return (
        -negative_profiles,
        actions,
        cost,
        result,
        None if budget is None else budget - cost,
        None if goal is None else max(0, goal - result),
    )


def inputs_for(overrides=None, *, request_changes=None, snapshot_changes=None):
    inputs = BASE | (overrides or {})
    request_fields = {
        "goal_event": "first_bot_start",
        "days": inputs["D"],
        "budget_usd": inputs["B"],
        "target_customers": inputs["Y"],
        **(request_changes or {}),
    }
    snapshot_fields = {
        "available_profiles": inputs["profiles"],
        "actions_per_profile_day": inputs["X"],
        "unique_targets": inputs["U"],
        "project_limit": inputs["P"],
        "fixed_cost_usd": inputs["F"],
        "price_per_action_usd": inputs["H"],
        "customers_per_action": inputs["C"],
        "measurement_status": MeasurementStatus.RELIABLE,
        **(snapshot_changes or {}),
    }
    return PlanningRequest(**request_fields), PlanningSnapshot(**snapshot_fields)


def metrics(option):
    return (
        option.profiles,
        option.actions,
        option.spend_usd,
        option.expected_customers,
        option.unspent_usd,
        option.goal_gap,
    )


class TestProjectGrowthPlanner(unittest.TestCase):
    def test_acceptance_vectors(self):
        for name, overrides, expected in ACCEPTANCE_CASES:
            with self.subTest(name=name):
                quote = plan(*inputs_for(overrides))
                self.assertEqual(quote.status, "ready")
                self.assertEqual(metrics(quote.selected), expected)
                self.assertFalse(quote.execution_authorized)
                self.assertEqual(
                    tuple(option.profiles for option in quote.options),
                    tuple(range((BASE | overrides)["profiles"] + 1)),
                )
                for amount in (
                    quote.selected.spend_usd,
                    quote.selected.expected_customers,
                    quote.selected.unspent_usd,
                    quote.selected.goal_gap,
                ):
                    self.assertTrue(amount is None or isinstance(amount, D))

    def test_explains_each_additional_profile_and_supply_limit(self):
        quote = plan(*inputs_for())
        self.assertEqual(quote.required_actions, 60)
        self.assertEqual(quote.required_budget_usd, D("120"))
        self.assertEqual(quote.minimum_profiles, 2)
        self.assertEqual(quote.budget_action_limit, 60)
        self.assertIn("supply_limited", quote.reasons)
        self.assertEqual(quote.selected, quote.options[2])
        first, second, third = quote.options[1:]
        self.assertEqual(first.expected_customers, D("6"))
        self.assertEqual(first.spend_usd, D("60"))
        self.assertEqual(second.incremental_customers, D("2"))
        self.assertEqual(second.incremental_spend_usd, D("20"))
        self.assertEqual(second.incremental_cac_usd, D("10"))
        self.assertEqual(third.incremental_customers, D(0))
        self.assertEqual(third.incremental_spend_usd, D(0))
        self.assertIsNone(third.incremental_cac_usd)
        self.assertIsNone(quote.options[0].cac_usd)

    def test_tied_active_caps_are_retained(self):
        quote = plan(*inputs_for({"B": "60", "U": 30, "P": 30}))
        for reason in ("supply_limited", "project_limit", "budget_limited"):
            self.assertIn(reason, quote.reasons)
        self.assertEqual(quote.selected.profiles, 1)

    def test_no_profile_and_project_limit_are_distinct(self):
        self.assertIn("account_missing", plan(*inputs_for({"profiles": 0})).reasons)
        self.assertIn("project_limit", plan(*inputs_for({"P": 30})).reasons)
        self.assertIn("supply_limited", plan(*inputs_for({"U": 0})).reasons)
        quote = plan(*inputs_for({"X": 0}))
        self.assertEqual(quote.selected.actions, 0)
        self.assertIsNone(quote.minimum_profiles)
        self.assertFalse(quote.execution_authorized)

    def test_extra_profile_only_identified_when_the_slot_cap_is_relievable(self):
        # An extra compatible profile can help when available slots alone limit work.
        quote = plan(*inputs_for({"profiles": 1}))
        self.assertIn("account_missing", quote.reasons)
        # Another cap can bind at the same slot count. In these cases there is
        # no basis for claiming a further profile would add work.
        for overrides in ({"U": 30}, {"P": 30}, {"B": "60"}, {"B": "61"}):
            with self.subTest(overrides=overrides):
                quote = plan(*inputs_for({"profiles": 1, **overrides}))
                self.assertEqual(quote.selected.actions, 30)
                self.assertNotIn("account_missing", quote.reasons)
        quote = plan(*inputs_for({"profiles": 0, "U": 0}))
        self.assertNotIn("account_missing", quote.reasons)

    def test_explicit_schedule_cannot_be_replaced_by_total_supply(self):
        # A has two slots for only one unique target; B has a slot for a different target.
        # P1 receives feasible matching cardinalities K(n), computed outside the planner.
        quote = plan(*inputs_for(
            {"D": 1, "X": 2, "P": 3, "U": 3, "profiles": 2},
            snapshot_changes={"profile_capacities": (0, 1, 2)},
        ))
        self.assertEqual(quote.selected.profiles, 2)
        self.assertEqual(quote.selected.actions, 2)
        self.assertEqual([o.action_capacity for o in quote.options], [0, 1, 2])

        quote = plan(*inputs_for(
            {"D": 1, "X": 1, "P": 2, "U": 2, "profiles": 2},
            snapshot_changes={"profile_capacities": (0, 1, 2)},
        ))
        self.assertEqual(quote.selected.actions, 2)

        # The union of permitted targets is 14, not 12 + 9 = 21.
        quote = plan(*inputs_for(
            {"U": 14, "profiles": 2},
            snapshot_changes={"profile_capacities": (0, 12, 14)},
        ))
        self.assertEqual(quote.selected.actions, 14)
        self.assertEqual(quote.options[2].incremental_customers, D("0.4"))
        self.assertEqual(quote.options[2].incremental_spend_usd, D(4))

    def test_explicit_schedule_cannot_ignore_a_project_ceiling(self):
        quote = plan(*inputs_for(
            {"P": 14, "U": 18, "profiles": 2},
            snapshot_changes={"profile_capacities": (0, 12, 18)},
        ))
        self.assertEqual(quote.selected.actions, 14)
        self.assertIn("project_limit", quote.reasons)

    def test_cac_ceiling_rejects_more_expensive_options_without_hiding_them(self):
        quote = plan(*inputs_for(request_changes={"max_cac_usd": "9"}))
        self.assertEqual(quote.selected.actions, 0)
        self.assertIn("max_cac_exceeded", quote.reasons)
        for option in quote.options[1:]:
            self.assertFalse(option.feasible)
            self.assertEqual(option.cac_usd, D(10))
            self.assertIn("max_cac_exceeded", option.reasons)

    def test_cac_ceiling_fixed_cost_can_make_larger_plan_feasible(self):
        quote = plan(*inputs_for(
            {"D": 10, "X": 1, "F": "10", "H": "1", "C": "1", "Y": 20},
            request_changes={"max_cac_usd": "1.5"},
        ))
        self.assertFalse(quote.options[1].feasible)
        self.assertEqual(quote.options[1].cac_usd, D(2))
        self.assertTrue(quote.options[2].feasible)
        self.assertEqual(quote.selected.profiles, 2)
        self.assertEqual(quote.selected.cac_usd, D("1.5"))
        self.assertEqual(quote.selected.spend_usd, D(30))

    def test_cac_rule_does_not_justify_extra_actions_beyond_requested_goal(self):
        # More than one placement would lower average CAC by spreading the
        # setup fee, but the customer's requested goal needs one placement.
        quote = plan(*inputs_for(
            {"D": 5, "X": 1, "F": "10", "H": "1", "C": "1", "Y": 1},
            request_changes={"max_cac_usd": "5"},
        ))
        self.assertEqual(quote.required_actions, 1)
        self.assertEqual(quote.required_budget_usd, D(11))
        self.assertEqual(quote.selected.actions, 0)
        self.assertIn("max_cac_exceeded", quote.reasons)
        self.assertTrue(all(option.actions <= 1 for option in quote.options))

    def test_rounding_in_the_explanation_cannot_relax_cac_ceiling(self):
        quote = plan(*inputs_for(
            {"D": 1, "X": 1, "P": 1, "U": 1, "C": "3", "H": "1", "Y": 3},
            request_changes={"max_cac_usd": "0.3333333333333333333333333333"},
        ))
        self.assertEqual(quote.selected.actions, 0)
        self.assertIn("max_cac_exceeded", quote.reasons)

    def test_goal_only_is_an_estimate_never_an_authorization(self):
        quote = plan(*inputs_for({"B": None, "Y": 7}))
        self.assertEqual(quote.required_budget_usd, D(70))
        self.assertEqual(quote.selected.spend_usd, D(70))
        self.assertIsNone(quote.selected.unspent_usd)
        self.assertFalse(quote.execution_authorized)

    def test_budget_selects_work_without_inventing_outcomes(self):
        for goal, measurement, status in (
            (None, MeasurementStatus.DISCONNECTED, "tracking_required"),
            ("BOT_START", MeasurementStatus.DISCONNECTED, "tracking_required"),
            ("BOT_START", MeasurementStatus.INSUFFICIENT, "pilot_required"),
        ):
            with self.subTest(goal=goal, status=status):
                # A cached rate must not leak through disconnected or weak measurement.
                quote = plan(*inputs_for(
                    {"Y": None}, request_changes={"goal_event": goal},
                    snapshot_changes={"measurement_status": measurement},
                ))
                self.assertEqual(quote.status, status)
                self.assertEqual(quote.goal_event, goal)
                self.assertIn(status, quote.reasons)
                self.assertIn("supply_limited", quote.reasons)
                self.assertEqual(metrics(quote.selected), (2, 40, D(80), None, D(40), None))
                self.assertEqual(quote.selected.incremental_spend_usd, D(20))
                self.assertEqual(quote.options[3].incremental_spend_usd, D(0))
                self.assertFalse(quote.execution_authorized)
                self.assertIsNone(quote.required_actions)
                self.assertIsNone(quote.required_budget_usd)
                self.assertIsNone(quote.minimum_profiles)
                for option in quote.options:
                    self.assertIsNone(option.expected_customers)
                    self.assertIsNone(option.cac_usd)
                    self.assertIsNone(option.incremental_customers)
                    self.assertIsNone(option.incremental_cac_usd)

    def test_placement_quote_respects_price_and_quota_evidence(self):
        request, snapshot = inputs_for(
            {"Y": None, "C": None, "F": "3", "B": "10"},
            request_changes={"goal_event": None},
            snapshot_changes={"measurement_status": MeasurementStatus.DISCONNECTED},
        )
        quote = plan(request, snapshot)
        self.assertEqual(metrics(quote.selected), (1, 3, D(9), None, D(1), None))
        zero = plan(replace(request, budget_usd=0), snapshot)
        self.assertEqual(metrics(zero.selected), (0, 0, D(0), None, D(0), None))
        self.assertFalse(zero.execution_authorized)
        for changes, reason in (
            ({"price_per_action_usd": None}, "price_required"),
            ({"fixed_cost_usd": None}, "price_required"),
            ({"price_per_action_usd": "0"}, "free_tariff_confirmation_required"),
            ({"unique_targets": None}, "capacity_required"),
            ({"project_limit": None}, "capacity_required"),
        ):
            with self.subTest(changes=changes):
                quote = plan(request, replace(snapshot, **changes))
                self.assertIsNone(quote.selected)
                self.assertIn(reason, quote.reasons)
                self.assertFalse(any(o.feasible for o in quote.options))

    def test_placement_quote_never_overrides_customer_constraints_or_measured_zero(self):
        request, snapshot = inputs_for(
            {"Y": None, "C": None}, snapshot_changes={"measurement_status": MeasurementStatus.DISCONNECTED},
        )
        for measurement in (MeasurementStatus.DISCONNECTED, MeasurementStatus.INSUFFICIENT):
            for changes in (
                {"target_customers": 1}, {"max_cac_usd": "0"}, {"max_cac_usd": "100"},
                {"target_customers": 1, "budget_usd": None},
            ):
                with self.subTest(measurement=measurement, changes=changes):
                    constrained = replace(request, **changes)
                    evidence = replace(snapshot, measurement_status=measurement)
                    self.assertIsNone(plan(constrained, evidence).selected)
                    with self.assertRaisesRegex(ValueError, "goal_event"):
                        plan(replace(constrained, goal_event=None), evidence)
        for measurement in (MeasurementStatus.INSUFFICIENT, MeasurementStatus.RELIABLE):
            with self.assertRaisesRegex(ValueError, "goal_event"):
                plan(replace(request, goal_event=None), replace(snapshot, measurement_status=measurement))
        for invalid in ("", "   "):
            with self.assertRaisesRegex(ValueError, "goal_event"):
                plan(replace(request, goal_event=invalid), snapshot)
        zero = plan(*inputs_for({"Y": None, "C": "0"}))
        self.assertEqual(zero.status, "review_required")
        self.assertIsNone(zero.selected)

    def test_measurement_states_do_not_fabricate_conversion(self):
        cases = (
            ("tracking_required", "0.2", MeasurementStatus.DISCONNECTED),
            ("pilot_required", None, MeasurementStatus.RELIABLE),
            ("pilot_required", "0.2", MeasurementStatus.INSUFFICIENT),
            ("review_required", "0", MeasurementStatus.RELIABLE),
        )
        for status, conversion, measurement_status in cases:
            with self.subTest(status=status, conversion=conversion):
                quote = plan(*inputs_for(
                    {"C": conversion},
                    snapshot_changes={"measurement_status": measurement_status},
                ))
                self.assertEqual(quote.status, status)
                self.assertIn(status, quote.reasons)
                self.assertIsNone(quote.selected)
                self.assertIsNone(quote.required_actions)
                self.assertIsNone(quote.required_budget_usd)
                self.assertIsNone(quote.minimum_profiles)
                self.assertFalse(quote.execution_authorized)
                self.assertGreater(quote.options[1].actions, 0)
                self.assertIsNotNone(quote.options[1].spend_usd)
                for option in quote.options:
                    self.assertIsNone(option.expected_customers)
                    self.assertIsNone(option.goal_gap)
                    self.assertIsNone(option.cac_usd)
                    self.assertIsNone(option.incremental_cac_usd)

    def test_missing_price_is_distinct_from_a_confirmed_zero_tariff(self):
        quote = plan(*inputs_for({"H": None}))
        self.assertEqual(quote.status, "price_required")
        self.assertIsNone(quote.selected)
        self.assertIsNone(quote.required_budget_usd)
        self.assertIsNone(quote.options[1].actions)
        self.assertIsNone(quote.options[1].spend_usd)
        quote = plan(*inputs_for({"F": None}))
        self.assertEqual(quote.status, "price_required")
        self.assertIsNone(quote.selected)

        quote = plan(*inputs_for({"H": "0"}))
        self.assertEqual(quote.status, "free_tariff_confirmation_required")
        self.assertIsNone(quote.selected)
        quote = plan(*inputs_for(
            {"H": "0", "F": "5", "B": "5"},
            snapshot_changes={"free_tariff_allowed": True},
        ))
        self.assertEqual(metrics(quote.selected), (2, 40, D(5), D(8), D(0), D(4)))
        self.assertIsNone(quote.budget_action_limit)
        self.assertFalse(quote.execution_authorized)
        quote = plan(*inputs_for(
            {"H": "0", "F": "5", "B": "4"},
            snapshot_changes={"free_tariff_allowed": True},
        ))
        self.assertEqual(metrics(quote.selected), (0, 0, D(0), D(0), D(4), D(12)))

    def test_explicit_free_tariff_can_project_work_with_zero_budget(self):
        quote = plan(*inputs_for(
            {"H": "0", "F": "0", "B": "0"},
            snapshot_changes={"free_tariff_allowed": True},
        ))
        self.assertEqual(metrics(quote.selected), (2, 40, D(0), D(8), D(0), D(4)))
        self.assertEqual(quote.selected.cac_usd, D(0))
        self.assertIsNone(quote.budget_action_limit)
        self.assertFalse(quote.execution_authorized)

    def test_unknown_capacity_cannot_be_treated_as_unlimited_or_measured_zero(self):
        for field in ("U", "P"):
            with self.subTest(field=field):
                quote = plan(*inputs_for({field: None}))
                self.assertEqual(quote.status, "capacity_required")
                self.assertIsNone(quote.selected)
                self.assertIsNone(quote.options[1].action_capacity)
                self.assertIsNone(quote.options[1].actions)
                self.assertIsNone(quote.options[1].spend_usd)
                self.assertFalse(quote.execution_authorized)

        quote = plan(*inputs_for({"U": None, "profiles": 2}, snapshot_changes={
            "profile_capacities": (0, 12, 14),
        }))
        self.assertEqual(quote.status, "ready")
        self.assertEqual(quote.selected.actions, 14)

        quote = plan(*inputs_for({"P": None, "profiles": 2}, snapshot_changes={
            "profile_capacities": (0, 12, 14),
        }))
        self.assertEqual(quote.status, "capacity_required")
        self.assertIsNone(quote.selected)
        self.assertIsNone(quote.options[1].action_capacity)

    def test_invalid_requests_fail_early(self):
        invalid = (
            {"days": 0},
            {"days": -1},
            {"days": 1.0},
            {"days": True},
            {"goal_event": ""},
            {"goal_event": None},
            {"currency": "EUR"},
            {"goal_event": "   "},
            {"target_customers": 0},
            {"target_customers": 1.5},
            {"target_customers": True},
            {"budget_usd": None, "target_customers": None},
            {"budget_usd": "-0.001"},
            {"budget_usd": 1.0},
            {"budget_usd": True},
            {"budget_usd": "NaN"},
            {"budget_usd": "Infinity"},
            {"budget_usd": D("-Infinity")},
            {"budget_usd": "text"},
            {"max_cac_usd": "-1"},
        )
        request, snapshot = inputs_for()
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                plan(replace(request, **changes), snapshot)

    def test_invalid_snapshots_fail_early(self):
        invalid = (
            {"available_profiles": -1},
            {"actions_per_profile_day": True},
            {"actions_per_profile_day": 1.5},
            {"unique_targets": -1},
            {"project_limit": -1},
            {"fixed_cost_usd": "-1"},
            {"price_per_action_usd": -1},
            {"price_per_action_usd": float("nan")},
            {"customers_per_action": "-1"},
            {"customers_per_action": D("NaN")},
            {"profile_capacities": (0, 12)},
            {"profile_capacities": (1, 12, 14, 15)},
            {"profile_capacities": (0, 12, 9, 15)},
            {"profile_capacities": (0, 12, 14, False)},
            {"profile_capacities": (0, -1, 14, 15)},
        )
        request, snapshot = inputs_for()
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                plan(request, replace(snapshot, **changes))

    def test_exact_subcent_floor_never_overspends(self):
        quote = plan(*inputs_for({"B": "0.000009", "H": "0.000003", "F": "0.000001"}))
        self.assertEqual(quote.selected.actions, 2)
        self.assertEqual(quote.selected.spend_usd, D("0.000007"))
        self.assertEqual(quote.selected.unspent_usd, D("0.000002"))

    def test_decimal_context_does_not_change_quote_or_eligibility(self):
        request, snapshot = inputs_for(
            {"D": 1, "X": 1, "P": 1, "U": 1, "C": "3", "H": "1", "Y": 3},
            request_changes={"max_cac_usd": "0.3333333333333333333333333333"},
        )
        expected = plan(request, snapshot)
        with localcontext() as context:
            context.prec = 2
            actual = plan(request, snapshot)
        self.assertEqual(actual, expected)
        self.assertEqual(actual.selected.actions, 0)

    def test_multiple_unknown_inputs_are_all_explained(self):
        quote = plan(*inputs_for(
            {"H": None, "U": None, "C": None},
            snapshot_changes={"measurement_status": MeasurementStatus.DISCONNECTED},
        ))
        self.assertEqual(quote.status, "tracking_required")
        self.assertTrue({"tracking_required", "price_required", "capacity_required"} <= set(quote.reasons))
        self.assertIsNone(quote.selected)
        self.assertIsNone(quote.options[1].expected_customers)
        self.assertFalse(quote.execution_authorized)

    def test_deterministic_without_external_io(self):
        request, snapshot = inputs_for()
        with ExitStack() as stack:
            guards = [
                stack.enter_context(patch(name, side_effect=AssertionError(name)))
                for name in (
                    "builtins.open",
                    "socket.create_connection",
                    "socket.socket",
                    "subprocess.Popen",
                )
            ]
            first_quote = plan(request, snapshot)
            second_quote = plan(request, snapshot)
            for guard in guards:
                guard.assert_not_called()
        self.assertEqual(first_quote, second_quote)
        self.assertEqual((request, snapshot), inputs_for())

    def test_small_scenarios_match_exhaustive_exact_oracle(self):
        for budget, target, price, conversion, fixed, max_cac, supply in product(
            ("0", "1", "4", None),
            (None, 1, 3),
            ("0.2", "0.7"),
            ("0.3", "1.5"),
            ("0", "0.5"),
            (None, "0.6", "2"),
            (0, 1, 5),
        ):
            if budget is None and target is None:
                continue
            values = {
                "B": budget,
                "Y": target,
                "H": price,
                "C": conversion,
                "F": fixed,
                "U": supply,
                "D": 2,
                "X": 1,
                "P": 6,
                "profiles": 3,
            }
            with self.subTest(values=values, max_cac=max_cac):
                quote = plan(*inputs_for(values, request_changes={"max_cac_usd": max_cac}))
                expected = exhaustive_expected(values, max_cac=max_cac)
                self.assertEqual(metrics(quote.selected), expected)


if __name__ == "__main__":
    unittest.main()
