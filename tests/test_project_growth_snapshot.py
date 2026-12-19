"""P2 reads durable state without acquiring, spending or querying providers."""

import unittest
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from app.project_growth_planner import MeasurementStatus, PlanningRequest, plan
from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE, ProjectGrowthSnapshotService
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
SELECTED = NOW - timedelta(days=60)
KEY_AT = NOW - timedelta(days=50)


class GuardedStore(MemoryRuntimeStateStore):
    """Fixture setup can write. Once frozen, the adapter may only read."""

    frozen = False

    def list_namespace(self, namespace, *, match=None):
        if self.frozen:
            required = {
                "distribution_analytics_event": "experiment_id",
                "distribution_experiment_spend": "experiment_id",
                "managed_distribution_assignment": "action_id",
                "customer_growth_balance_topups": "project_id",
                "customer_growth_balance_transactions": "project_id",
                "customer_growth_balance_service_charges": "project_id",
                "customer_growth_balance_fee_holds": "project_id",
                "meta_direct_billing_budgets": "project_id",
                "distribution_experiment": "product_id",
            }
            if namespace in required and required[namespace] not in (match or {}):
                raise AssertionError(f"Unscoped snapshot read: {namespace}")
        return super().list_namespace(namespace, match=match)

    def _writable(self):
        if self.frozen:
            raise AssertionError("Unexpected snapshot store write")

    def put(self, namespace, entity_key, payload):
        self._writable()
        return super().put(namespace, entity_key, payload)

    def delete(self, namespace, entity_key):
        self._writable()
        return super().delete(namespace, entity_key)

    def put_if_absent(self, namespace, entity_key, payload):
        self._writable()
        return super().put_if_absent(namespace, entity_key, payload)

    def compare_and_swap(self, namespace, entity_key, expected, replacement):
        self._writable()
        return super().compare_and_swap(namespace, entity_key, expected, replacement)

    def insert_snapshots(self, rows):
        self._writable()
        return super().insert_snapshots(rows)

    def replace_snapshots(self, changes):
        self._writable()
        return super().replace_snapshots(changes)

    def clear_namespace(self, namespace):
        self._writable()
        return super().clear_namespace(namespace)


class TestProjectGrowthSnapshot(unittest.TestCase):
    def setUp(self):
        self.store = GuardedStore()
        self.project_id, self.product_id = str(uuid4()), str(uuid4())
        self.project = {
            "id": self.project_id, "product_id": self.product_id,
            "budget_usd": "120",
            "channel_preferences": {"TELEGRAM": "AUTO", "TIKTOK": "OFF"},
            "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
            "customer_token_hash": "secret-project-access",
        }
        self.product = {
            "id": self.product_id, "status": "CONFIRMED",
            "name": "Synthetic product",
            "allowed_channels": ["TELEGRAM", "INSTAGRAM", "TIKTOK"],
            "max_cac": "12.001",
        }
        self.save("customer_acquisition_projects", self.project_id, self.project)
        self.save("product_intake", self.product_id, {"product": self.product})
        self.selection = {
            "asset_type": "bot", "event_type": "BOT_START", "revision": "goal-r1",
            "project_id": self.project_id, "selected_at": SELECTED.isoformat(),
            "bot_url": "https://t.me/private_fixture",
        }
        self.save("customer_results_connection", self.product_id, self.selection)

    def save(self, namespace, key, row):
        self.store.put(namespace, key, row)

    def capture(self, days=30):
        self.store.frozen = True
        try:
            with (
                patch("app.growth_balance.GrowthBalanceSettlementService.funding_readiness",
                      side_effect=AssertionError("provider funding call")),
                patch("socket.create_connection", side_effect=AssertionError("network call")),
            ):
                return ProjectGrowthSnapshotService(
                    self.store, execution_fee_reader=lambda: Decimal("0.001")
                ).capture(self.project, days=days, now=NOW)
        finally:
            self.store.frozen = False

    def key(self, *, verified=True):
        self.save("distribution_event_ingestion_key", self.product_id, {
            "product_id": self.product_id, "key_digest": "secret-key-digest",
            "key_hint": "private-key-hint", "created_at": KEY_AT.isoformat(),
        })
        if verified:
            self.save("customer_results_connection_test", f"goal-r1:{KEY_AT.isoformat()}", {
                "verified_at": (KEY_AT + timedelta(minutes=1)).isoformat(),
            })

    def experiment(self, platform="TELEGRAM", *, belongs=True, metadata=None):
        experiment, action = str(uuid4()), str(uuid4())
        self.save("distribution_experiment", experiment, {
            "id": experiment, "product_id": self.product_id if belongs else str(uuid4()), "action_id": action,
        })
        self.save("distribution_action", action, {
            "id": action, "experiment_id": experiment, "platform": platform,
            "action_type": "COMMENT", "operational_metadata": metadata or {},
        })
        return experiment, action

    def event(self, experiment, actor, *, at=NOW - timedelta(days=2), **changes):
        event = str(uuid4())
        self.save("distribution_analytics_event", event, {
            "event_id": event, "experiment_id": experiment, "event_type": "BOT_START", "actor_id": actor,
            "occurred_at": at.isoformat(), "properties": {}, "results_revision": "goal-r1",
            "results_key_at": KEY_AT.isoformat(),
            "results_received_at": (at + timedelta(minutes=1)).isoformat(),
            "results_source": "TELEGRAM",
            **changes,
        })

    def test_unknown_data_remains_unknown_and_customer_fee_is_not_all_in_price(self):
        q = self.capture()
        self.assertEqual(q.allowed_channels, ("INSTAGRAM", "TELEGRAM"))
        self.assertTrue(q.mechanism_supported)
        self.assertEqual(q.goal_event, "BOT_START")
        self.assertEqual(q.goal_revision, "goal-r1")
        self.assertEqual(q.configured_budget_usd, Decimal("120"))
        self.assertEqual(q.configured_max_cac_usd, Decimal("12.001"))
        self.assertIsNone(q.planning.unique_targets)
        self.assertIsNone(q.planning.project_limit)
        self.assertIsNone(q.planning.fixed_cost_usd)
        self.assertIsNone(q.planning.price_per_action_usd)
        self.assertIsNone(q.planning.customers_per_action)
        self.assertEqual(q.planning.measurement_status, MeasurementStatus.DISCONNECTED)
        self.assertEqual(q.facts.telegram_execution_fee_usd, Decimal("0.001"))
        self.assertEqual(q.facts.price_source, "configured_telegram_execution_fee_only")
        self.assertIsNone(q.facts.goal_count)
        self.assertIsNone(q.facts.telegram_goal_count)
        self.assertEqual(q.facts.known_communities, 0)
        self.assertIsNone(q.wallet.launch_limit_usd)
        self.assertEqual(q.wallet.spendable_usd, Decimal(0))
        self.assertNotIn("secret-project-access", str(asdict(q)))
        self.assertNotIn("private_fixture", str(asdict(q)))

    def test_saved_legacy_state_is_a_bound_not_a_future_supply_forecast(self):
        self.save("customer_telegram_connection", self.project_id, {
            "project_id": self.project_id, "status": "ACTIVE", "telegram_user_id": 1234,
            "secret_reference": "private-session-reference", "username": "private-user",
            "connected_at": KEY_AT.isoformat(),
        })
        self.save("customer_telegram_automation_authorization", self.project_id, {
            "project_id": self.project_id, "status": "ENABLED", "max_publishes_per_day": 2,
            "authorized_at": SELECTED.isoformat(),
        })
        q = self.capture()
        self.assertEqual(q.facts.legacy_connected_profiles, 1)
        self.assertEqual(q.planning.available_profiles, 1)
        self.assertEqual(q.planning.actions_per_profile_day, 2)
        self.assertEqual(q.planning.project_limit, 60)
        self.assertIsNone(q.planning.unique_targets)
        self.assertIn("telegram_capacity_unverified", q.diagnostics)
        self.assertNotIn("private-session-reference", str(asdict(q)))
        self.assertNotIn("private-user", str(asdict(q)))

        self.project["channel_preferences"]["TELEGRAM"] = "OFF"
        self.save("customer_acquisition_projects", self.project_id, self.project)
        paused = self.capture()
        self.assertFalse(paused.mechanism_supported)
        self.assertEqual(paused.facts.legacy_connected_profiles, 1)
        self.assertEqual(paused.planning.available_profiles, 0)
        self.assertIsNone(paused.planning.project_limit)

    def test_zero_confirmed_publications_does_not_establish_zero_conversion(self):
        self.key()
        q = self.capture()
        self.assertEqual(q.facts.goal_observation_state, "verified")
        self.assertEqual(q.facts.confirmed_telegram_publications, 0)
        self.assertEqual(q.planning.measurement_status, MeasurementStatus.INSUFFICIENT)
        self.assertIsNone(q.planning.customers_per_action)
        self.assertIsNone(q.facts.goal_count)
        self.assertIn("goal_cohort_unavailable", q.diagnostics)

    def test_channel_switch_and_product_forecast_have_separate_diagnostics(self):
        self.save("customer_telegram_connection", self.project_id, {
            "project_id": self.project_id, "status": "ACTIVE", "telegram_user_id": 1234,
        })
        self.save("customer_telegram_automation_authorization", self.project_id, {
            "project_id": self.project_id, "status": "ENABLED", "max_publishes_per_day": 2,
            "allow_community_joins": False,
        })
        self.save("growth_mandate", self.product_id, {
            "product_id": self.product_id, "status": "ACTIVE", "allowed_platforms": ["TELEGRAM"],
        })
        for channels, preference, reason in (
            (None, "AUTO", "forecast_channels_missing"),
            ([], "AUTO", "forecast_channels_missing"),
            (["  "], "AUTO", "forecast_channels_missing"),
            (["INSTAGRAM"], "AUTO", "telegram_excluded_from_forecast"),
            ([], "RESEARCH_ONLY", "forecast_channels_missing"),
            ([], "OFF", "telegram_channel_off"),
            (["TELEGRAM"], "OFF", "telegram_channel_off"),
            (["TELEGRAM"], " off ", "telegram_channel_off"),
        ):
            with self.subTest(channels=channels, preference=preference):
                self.project["channel_preferences"]["TELEGRAM"] = preference
                self.save("customer_acquisition_projects", self.project_id, self.project)
                self.save("product_intake", self.product_id, {
                    "product": {**self.product, "allowed_channels": channels},
                })
                snapshot = self.capture()
                self.assertEqual(set(snapshot.diagnostics) & {
                    "forecast_channels_missing", "telegram_excluded_from_forecast",
                    "telegram_channel_off", "telegram_not_selected",
                }, {reason})
                self.assertFalse(snapshot.mechanism_supported)
                self.assertNotIn("TELEGRAM", snapshot.allowed_channels)
                self.assertEqual(snapshot.facts.legacy_connected_profiles, 1)
                self.assertEqual(snapshot.planning.available_profiles, 0)
                self.assertIsNone(snapshot.planning.project_limit)

    def test_aggregate_live_event_verifies_delivery_but_not_unique_customers(self):
        self.key(verified=False)
        experiment, _ = self.experiment()
        self.event(experiment, None, properties={"count": 20})
        q = self.capture()
        self.assertEqual(q.facts.goal_observation_state, "observed")
        self.assertEqual(q.planning.measurement_status, MeasurementStatus.INSUFFICIENT)
        self.assertIsNone(q.facts.goal_count)
        self.assertIsNone(q.planning.customers_per_action)

    def test_first_result_is_deduplicated_using_owned_current_goal_evidence(self):
        self.key()
        exp, action = self.experiment()
        other, _ = self.experiment("INSTAGRAM")
        foreign, _ = self.experiment(belongs=False)
        hidden, _ = self.experiment(metadata={"customer_project_id": str(uuid4())})
        self.event(exp, "private-person-one", at=NOW - timedelta(days=4))
        self.event(other, "private-person-one", results_source="INSTAGRAM")
        self.event(other, "private-person-two", results_source="INSTAGRAM")
        self.event(exp, "old-customer", at=NOW - timedelta(days=40), results_revision="old")
        self.event(exp, "old-customer")
        self.event(exp, "old-key", results_key_at=(KEY_AT - timedelta(days=1)).isoformat())
        self.event(exp, "old-revision", results_revision="old")
        self.event(exp, "synthetic", properties={"synthetic": True})
        self.event(exp, "wrong-platform", results_source="INSTAGRAM")
        self.event(exp, None, properties={"count": 15})
        self.event(foreign, "cross-project")
        self.event(hidden, "hidden-customer")
        self.event(exp, "another-event", event_type="PAID")
        self.save("customer_telegram_publish_receipt", action, {
            "action_id": action, "outcome": "EXECUTED", "published_at": (NOW - timedelta(days=1)).isoformat(),
            "executed_url": "https://t.me/private_target/1",
        })
        q = self.capture()
        self.assertEqual(q.facts.goal_count, 2)
        self.assertEqual(q.facts.telegram_goal_count, 1)
        self.assertEqual(q.facts.confirmed_telegram_publications, 1)
        self.assertIsNone(q.planning.customers_per_action)
        serialized = str(asdict(q))
        for secret in ("private-person-one", "private-person-two", "private_target", "secret-key-digest"):
            self.assertNotIn(secret, serialized)

    def test_wallet_uses_exact_existing_launch_limit_holds_and_charges(self):
        self.save("customer_growth_balance_topups", "fund", {
            "project_id": self.project_id, "state": "PAID", "amount_cents": 10000,
        })
        self.save("customer_growth_balance_launch_limits", self.project_id, {
            "project_id": self.project_id, "limit_cents": 2000,
            "historical_media_cents": 500, "historical_fee_cents": 50,
        })
        charge_key = f"{self.project_id}:charge"
        self.save("customer_growth_balance_service_charges", charge_key, {
            "project_id": self.project_id, "category": "TELEGRAM_EXECUTION_FEE",
            "amount_micros": 1_500_000, "created_at": (NOW - timedelta(days=1)).isoformat(),
        })
        self.save("customer_growth_balance_fee_holds", "existing-charge-hold", {
            "project_id": self.project_id, "storage_key": charge_key, "amount_micros": 1_500_000,
        })
        self.save("customer_growth_balance_fee_holds", "new-hold", {
            "project_id": self.project_id, "storage_key": f"{self.project_id}:new-hold",
            "amount_micros": 500_000,
        })
        experiment, _ = self.experiment()
        self.save("distribution_experiment_spend", "provider", {
            "experiment_id": experiment, "category": "DISTRIBUTION_SPEND",
            "evidence_kind": "OBSERVED", "amount": 5,
        })
        self.save("distribution_experiment_spend", "operating", {
            "experiment_id": experiment, "category": "OPERATING_COST",
            "evidence_kind": "OBSERVED", "amount": 90,
            "properties": {"private_cost": "internal-cost-label"},
        })
        self.save("customer_growth_balance_topups", "other-fund", {
            "project_id": str(uuid4()), "state": "PAID", "amount_cents": 99_999,
        })
        q = self.capture()
        self.assertEqual(q.wallet.funded_usd, Decimal(100))
        self.assertEqual(q.wallet.used_usd, Decimal(7))
        self.assertEqual(q.wallet.reserved_usd, Decimal("0.5"))
        self.assertEqual(q.wallet.available_usd, Decimal("92.5"))
        self.assertEqual(q.wallet.launch_limit_usd, Decimal(20))
        self.assertEqual(q.wallet.launch_limit_remaining_usd, Decimal("12.5"))
        self.assertEqual(q.wallet.spendable_usd, Decimal("12.5"))
        self.assertEqual(q.facts.observed_telegram_execution_fees_usd, Decimal("1.5"))
        self.assertIsNone(q.planning.price_per_action_usd)
        self.assertNotIn("internal-cost-label", str(asdict(q)))

    def test_unknown_or_ambiguous_product_scope_never_exposes_shared_history(self):
        foreign = str(uuid4())
        self.save("customer_acquisition_projects", foreign, {
            "id": foreign, "product_id": self.product_id,
        })
        q = self.capture()
        self.assertIsNone(q.product_id)
        self.assertIsNone(q.goal_event)
        self.assertIsNone(q.goal_revision)
        self.assertIsNone(q.wallet.spendable_usd)
        self.assertFalse(q.mechanism_supported)
        self.assertIn("product_scope_ambiguous", q.diagnostics)

    def test_cross_project_goal_selection_requires_a_new_selection(self):
        self.selection["project_id"] = str(uuid4())
        self.save("customer_results_connection", self.product_id, self.selection)
        q = self.capture()
        self.assertIsNone(q.goal_event)
        self.assertIsNone(q.goal_revision)
        self.assertIn("goal_selection_required", q.diagnostics)

    def approved_evidence(self, *, customers=8):
        self.key()
        self.save("customer_telegram_connection", self.project_id, {
            "project_id": self.project_id, "status": "ACTIVE", "telegram_user_id": 1234,
            "connected_at": KEY_AT.isoformat(), "last_verified_at": KEY_AT.isoformat(),
        })
        self.save("customer_telegram_automation_authorization", self.project_id, {
            "project_id": self.project_id, "status": "ENABLED", "max_publishes_per_day": 2,
            "authorized_at": SELECTED.isoformat(),
        })
        snapshot = self.capture()
        scope = {
            field: getattr(snapshot, field)
            for field in (
                "project_id", "product_id", "product_revision", "goal_event",
                "goal_revision", "goal_key_issued_at", "telegram_connection_revision",
                "telegram_authorization_revision",
            )
        }
        horizon_start = NOW - timedelta(minutes=1)
        return {
            **scope, "approved": True, "mechanism": "TELEGRAM_COMMUNITY", "days": 30,
            "observed_at": (NOW - timedelta(minutes=2)).isoformat(),
            "horizon_start": horizon_start.isoformat(),
            "horizon_end": (horizon_start + timedelta(days=30)).isoformat(),
            "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
            "tariff": {
                "source": "verified_customer_tariff", "revision": "tariff-v1",
                "all_in_confirmed": True, "fixed_cost_usd": "0", "price_per_action_usd": "2",
                "free_tariff_allowed": False,
            },
            "capacity": {
                "source": "verified_compatible_schedule", "revision": "schedule-v1",
                "available_profiles": 1, "actions_per_profile_day": 2, "project_limit": 60,
                "unique_targets": 40, "profile_capacities": [0, 40],
            },
            "conversion": {
                "source": "verified_mature_unique_cohort", "revision": "cohort-v1",
                "coverage_complete": True, "attribution_level": "ACTION",
                "confirmed_placements": 40, "unique_customers": customers,
                "cohort_start": (NOW - timedelta(days=30)).isoformat(),
                "cohort_end": (NOW - timedelta(days=15)).isoformat(),
                "matured_at": (NOW - timedelta(days=8)).isoformat(),
            },
        }

    def test_approved_server_evidence_drives_ready_pure_quote(self):
        evidence = self.approved_evidence()
        self.save(PLANNING_EVIDENCE_NAMESPACE, self.project_id, evidence)
        snapshot = self.capture()
        self.assertEqual(snapshot.planning.measurement_status, MeasurementStatus.RELIABLE)
        self.assertEqual(snapshot.planning.customers_per_action, Decimal("0.2"))
        self.assertEqual(snapshot.facts.sample_placements, 40)
        self.assertEqual(snapshot.facts.sample_customers, 8)
        self.assertEqual(snapshot.facts.price_source, "verified_customer_tariff")
        self.assertIsNotNone(snapshot.planning_evidence_revision)
        self.assertFalse(
            {"telegram_capacity_unverified", "goal_cohort_unavailable"} & set(snapshot.diagnostics)
        )
        quote = plan(PlanningRequest(
            days=30, goal_event="BOT_START", budget_usd="120", target_customers=12,
        ), snapshot.planning)
        self.assertEqual(quote.status, "ready")
        self.assertEqual(quote.selected.profiles, 1)
        self.assertEqual(quote.selected.spend_usd, Decimal(80))
        self.assertEqual(quote.selected.expected_customers, Decimal(8))
        self.assertFalse(quote.execution_authorized)
        self.assertEqual(snapshot.wallet.spendable_usd, Decimal(0))

    def test_proven_zero_mature_cohort_does_not_trigger_growth(self):
        self.save(PLANNING_EVIDENCE_NAMESPACE, self.project_id, self.approved_evidence(customers=0))
        snapshot = self.capture()
        self.assertEqual(snapshot.planning.customers_per_action, Decimal(0))
        self.assertEqual(snapshot.facts.sample_customers, 0)
        quote = plan(PlanningRequest(days=30, goal_event="BOT_START", budget_usd=100), snapshot.planning)
        self.assertEqual(quote.status, "review_required")
        self.assertIsNone(quote.selected)

    def test_stale_or_incomplete_approved_evidence_is_ignored(self):
        source = self.approved_evidence()
        cases = [
            ("goal_revision", "old"),
            ("valid_until", (NOW - timedelta(seconds=1)).isoformat()),
            ("goal_key_issued_at", SELECTED.isoformat()),
            ("days", 29),
            ("approved", False),
            ("mechanism", "META_ADS"),
            ("horizon_end", NOW.isoformat()),
            ("tariff", {**source["tariff"], "all_in_confirmed": False}),
            ("tariff", {**source["tariff"], "price_per_action_usd": 0.001}),
            ("tariff", {**source["tariff"], "source": "internal_operating_cost"}),
            ("capacity", {**source["capacity"], "available_profiles": 2, "profile_capacities": [0, 20, 40]}),
            ("capacity", {**source["capacity"], "project_limit": 90}),
            ("capacity", {**source["capacity"], "unique_targets": 30}),
            ("conversion", {**source["conversion"], "coverage_complete": False}),
            ("conversion", {**source["conversion"], "confirmed_placements": 0}),
            ("conversion", {**source["conversion"], "matured_at": (NOW + timedelta(days=1)).isoformat()}),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                row = deepcopy(source)
                row[field] = value
                self.save(PLANNING_EVIDENCE_NAMESPACE, self.project_id, row)
                snapshot = self.capture()
                self.assertIsNone(snapshot.planning.customers_per_action)
                self.assertIsNone(snapshot.planning_evidence_revision)
                self.assertIn("planning_evidence_invalid", snapshot.diagnostics)

    def test_changed_legacy_session_generation_invalidates_evidence(self):
        self.save(PLANNING_EVIDENCE_NAMESPACE, self.project_id, self.approved_evidence())
        connection = self.store.get("customer_telegram_connection", self.project_id)
        connection["connected_at"] = (NOW - timedelta(minutes=1)).isoformat()
        self.save("customer_telegram_connection", self.project_id, connection)
        snapshot = self.capture()
        self.assertIsNone(snapshot.planning_evidence_revision)
        self.assertIn("planning_evidence_invalid", snapshot.diagnostics)

    def test_work_only_evidence_keeps_pilot_status_and_checks_current_authorization(self):
        row = self.approved_evidence()
        for key in ("conversion", "goal_revision", "goal_key_issued_at", "goal_event"):
            del row[key]
        self.save(PLANNING_EVIDENCE_NAMESPACE, self.project_id, row)
        snapshot = self.capture()
        self.assertEqual(snapshot.planning.price_per_action_usd, Decimal("2"))
        self.assertEqual(snapshot.planning.profile_capacities, (0, 40))
        self.assertEqual(snapshot.planning.measurement_status, MeasurementStatus.INSUFFICIENT)
        self.assertIsNone(snapshot.planning.customers_per_action)
        self.assertIsNone(snapshot.facts.conversion_source)
        self.assertIn("goal_cohort_unavailable", snapshot.diagnostics)
        self.assertNotIn("telegram_tariff_incomplete", snapshot.diagnostics)
        auth = self.store.get("customer_telegram_automation_authorization", self.project_id)
        self.save("customer_telegram_automation_authorization", self.project_id, {
            **auth, "status": "PAUSED",
        })
        self.assertIsNone(self.capture().planning_evidence_revision)

    def test_incomplete_or_stale_work_inputs_are_not_used_without_tracking(self):
        row = self.approved_evidence()
        self.store.delete("customer_results_connection", self.product_id)
        for key in ("conversion", "goal_revision", "goal_key_issued_at", "goal_event"):
            del row[key]
        for changes in (
            {"goal_revision": "stale"},
            {"telegram_authorization_revision": "stale"},
            {"product_id": str(uuid4())},
            {"valid_until": NOW.isoformat()},
            {"tariff": {**row["tariff"], "all_in_confirmed": False}},
            {"capacity": {**row["capacity"], "profile_capacities": [0, 41]}},
            {"conversion": {}},
        ):
            with self.subTest(changes=changes):
                self.save(PLANNING_EVIDENCE_NAMESPACE, self.project_id, {**row, **changes})
                snapshot = self.capture()
                self.assertIsNone(snapshot.planning_evidence_revision)
                self.assertIsNone(snapshot.planning.price_per_action_usd)
                self.assertIsNone(snapshot.planning.profile_capacities)
                self.assertIn("planning_evidence_invalid", snapshot.diagnostics)

    def test_ambiguous_assignment_and_analytics_cost_cannot_double_debit_wallet(self):
        experiment, action = self.experiment()
        self.save("distribution_experiment_spend", "provider", {
            "experiment_id": experiment, "amount": 5, "category": "DISTRIBUTION_SPEND",
            "evidence_kind": "OBSERVED",
        })
        self.save("managed_distribution_assignment", "receipt", {
            "action_id": action, "status": "FULFILLED",
            "cost": {"distribution_spend_usd": 5},
        })
        q = self.capture()
        self.assertIsNone(q.wallet.spendable_usd)
        self.assertIn("wallet_unavailable", q.diagnostics)

    def test_invalid_observed_spend_does_not_become_zero(self):
        experiment, _ = self.experiment()
        self.save("distribution_experiment_spend", "malformed", {
            "experiment_id": experiment, "category": "DISTRIBUTION_SPEND",
            "evidence_kind": "OBSERVED", "amount": "unknown",
        })
        q = self.capture()
        self.assertIsNone(q.wallet.spendable_usd)
        self.assertIn("wallet_unavailable", q.diagnostics)


if __name__ == "__main__":
    unittest.main()
