"""HTTP-level P2 contract, using a real account/session and isolated runtime state."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import app.customer_account as account_module
import app.customer_account_routes as account_routes
import app.customer_growth_plan_routes as plan_routes
from app.config import Settings, get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CUSTOMER_ACCOUNT_SESSION_NAMESPACE,
    CustomerAccountService,
)
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, CustomerFunnelService
from app.customer_schemas import CustomerPreviewRequest
from app.distribution_event_ingestion import (
    DISTRIBUTION_EVENT_KEY_NAMESPACE,
    DistributionEventKeyService,
)
from app.growth_balance import (
    GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE,
    GROWTH_BALANCE_TOPUP_NAMESPACE,
)
from app.main import app
from app.project_growth_plan_store import HEAD_NAMESPACE, IDEMPOTENCY_NAMESPACE, VERSION_NAMESPACE
from app.project_growth_planner import MeasurementStatus, PlanningSnapshot
from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE, ProjectGrowthSnapshotService
from app.runtime_store import MemoryRuntimeStateStore

PLAN_NAMESPACES = {HEAD_NAMESPACE, IDEMPOTENCY_NAMESPACE, VERSION_NAMESPACE}
INPUT = {"days": 30, "budget_usd": "120.001", "target_customers": 12, "max_cac_usd": "10"}


@dataclass
class Owner:
    client: TestClient
    store: MemoryRuntimeStateStore
    project_id: str
    product_id: str
    account_id: str

    @property
    def path(self):
        return f"/customer/workspace/{self.project_id}"

    def change_project(self, **changes):
        project = self.store.get(CUSTOMER_PROJECT_NAMESPACE, self.project_id)
        self.store.put(CUSTOMER_PROJECT_NAMESPACE, self.project_id, {**project, **changes})

    def set_goal(self, event_type="PAID"):
        self.store.put("customer_results_connection", self.product_id, {
            "project_id": self.project_id,
            "revision": uuid4().hex,
            "asset_type": "website",
            "event_type": event_type,
            "bot_url": None,
            "selected_at": datetime.now(UTC).isoformat(),
        })

    def preview(self, request=None):
        response = self.client.post(f"{self.path}/growth-plan/preview", json=request or INPUT)
        assert response.status_code == 200, response.text
        return response.json()

    def save(self, body):
        return self.client.post(f"{self.path}/growth-plans", json=body)


@pytest.fixture
def make_owner(monkeypatch):
    store = MemoryRuntimeStateStore()
    funnel = CustomerFunnelService(store)
    accounts = CustomerAccountService(store)
    settings = Settings(_env_file=None, operator_auth_required=True)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setattr(account_module, "customer_funnel_service", funnel)
    monkeypatch.setattr(account_routes, "customer_account_service", accounts)
    monkeypatch.setattr(plan_routes, "customer_account_service", accounts)
    monkeypatch.setattr(plan_routes, "get_runtime_store", lambda: store)
    # Registration has its own best-effort dogfood event. It must not touch the
    # real process's unrelated runtime state during these isolated tests.
    monkeypatch.setattr(account_routes.self_dogfood_service, "record_project_event_best_effort",
                        lambda *args, **kwargs: None)

    def make(*, goal=True):
        preview = funnel.create_preview(CustomerPreviewRequest(
            brief="Synthetic bookkeeping assistant for independent developers.",
            website_url="https://example.com",
            market="United States",
            goal="Acquire first paying users",
            budget_usd=120,
        ))
        client = TestClient(app)
        response = client.post("/customer/account/register", json={
            "email": f"growth-plan-{uuid4().hex}@example.com",
            "password": "synthetic-password-for-test",
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        })
        assert response.status_code == 200, response.text
        owner = Owner(client, store, str(preview.project_id), str(uuid4()), response.json()["account_id"])
        owner.change_project(
            product_id=owner.product_id,
            channel_preferences={"TELEGRAM": "AUTO", "INSTAGRAM": "OFF", "REDDIT": "OFF", "TIKTOK": "OFF"},
            channel_publisher_modes={"TELEGRAM": "CLIENT_OWNED"},
            selected_platform="TELEGRAM",
        )
        store.put("product_intake", owner.product_id, {
            "product": {
                "id": owner.product_id,
                "status": "CONFIRMED",
                "name": "Synthetic bookkeeping assistant",
                "description": "Bookkeeping software for developers.",
                "allowed_channels": ["TELEGRAM"],
            },
        })
        if goal:
            owner.set_goal()
        return owner

    return make


@pytest.fixture
def owner(make_owner):
    return make_owner()


def _save_body(preview, *, revision=0, key=None, request=None):
    return {
        **(request or INPUT),
        "snapshot_hash": preview["snapshot_hash"],
        "as_of": preview["as_of"],
        "expected_revision": revision,
        "idempotency_key": key or uuid4().hex,
    }


def _non_plan_state(store):
    # This fixture deliberately uses the in-memory implementation. Check the
    # complete set of unrelated rows, not just a few guessed namespaces.
    return deepcopy({key: value for key, value in store._payloads.items() if key[0] not in PLAN_NAMESPACES})


def _forbid_external_calls(patcher):
    def forbidden(*args, **kwargs):
        raise AssertionError("A forecast cannot call an external provider or mutate autoplanning")

    patcher.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    patcher.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    patcher.setattr(account_routes.customer_autopilot_service, "overview", forbidden)
    patcher.setattr(account_routes.self_dogfood_service, "record_project_event_best_effort", forbidden)


def _forbid_writes(patcher, store):
    def forbidden(*args, **kwargs):
        raise AssertionError("A read-only forecast attempted a runtime write")

    for method in ("put", "put_if_absent", "insert_snapshots", "compare_and_swap",
                   "replace_snapshots", "delete", "clear_namespace"):
        patcher.setattr(store, method, forbidden)


def _assert_no_effect(response):
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers.get("cache-control", "")
    data = response.json()
    assert data["execution_authorized"] is False
    if data.get("quote") is not None:
        assert data["quote"]["execution_authorized"] is False
    return data


def test_get_and_preview_are_read_only_and_preserve_unknown_measurement(owner, monkeypatch):
    before = deepcopy(owner.store._payloads)
    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        _forbid_writes(guard, owner.store)
        initial = _assert_no_effect(owner.client.get(f"{owner.path}/growth-plan"))
        preview = _assert_no_effect(owner.client.post(f"{owner.path}/growth-plan/preview", json=INPUT))
    assert owner.store._payloads == before
    assert initial["current_version"] is None
    assert preview["project_id"] == owner.project_id
    assert preview["product_id"] == owner.product_id
    assert preview["goal_event"] == "PAID"
    assert preview["request"]["budget_usd"] == INPUT["budget_usd"]
    assert preview["can_save"] is True
    assert preview["quote"]["selected"] is None
    assert preview["quote"]["status"] == "tracking_required"
    assert all(option["expected_customers"] is None for option in preview["quote"]["options"])


def test_missing_target_does_not_fabricate_goal_or_forecast(make_owner, monkeypatch):
    owner = make_owner(goal=False)
    before = deepcopy(owner.store._payloads)
    with monkeypatch.context() as guard:
        _forbid_writes(guard, owner.store)
        _forbid_external_calls(guard)
        preview = _assert_no_effect(owner.client.post(f"{owner.path}/growth-plan/preview", json=INPUT))
    assert owner.store._payloads == before
    assert preview["goal_event"] is None
    assert preview["quote"] is None
    assert preview["can_save"] is False


def test_budget_only_without_goal_uses_reviewed_work_inputs_and_never_authorizes(make_owner, monkeypatch):
    owner = make_owner(goal=False)
    request = {"days": 30, "budget_usd": "120"}
    start = datetime.now(UTC) - timedelta(minutes=1)
    owner.store.put("customer_telegram_connection", owner.project_id, {
        "project_id": owner.project_id, "status": "ACTIVE", "telegram_user_id": 1234,
        "connected_at": start.isoformat(), "last_verified_at": start.isoformat(),
    })
    owner.store.put("customer_telegram_automation_authorization", owner.project_id, {
        "project_id": owner.project_id, "status": "ENABLED", "max_publishes_per_day": 2,
        "authorized_at": start.isoformat(),
    })
    unknown = owner.preview(request)
    assert unknown["quote"]["selected"] is None
    assert {"price_required", "capacity_required"} <= set(unknown["diagnostics"])

    project = owner.store.get(CUSTOMER_PROJECT_NAMESPACE, owner.project_id)
    scope = ProjectGrowthSnapshotService(owner.store).capture(project, days=30, now=datetime.now(UTC))
    evidence = {
        "project_id": owner.project_id, "product_id": owner.product_id,
        "product_revision": scope.product_revision,
        "telegram_connection_revision": scope.telegram_connection_revision,
        "telegram_authorization_revision": scope.telegram_authorization_revision,
        "approved": True, "mechanism": "TELEGRAM_COMMUNITY", "days": 30,
        "observed_at": start.isoformat(), "horizon_start": start.isoformat(),
        "horizon_end": (start + timedelta(days=30)).isoformat(),
        "valid_until": (start + timedelta(minutes=5)).isoformat(),
        "tariff": {
            "source": "verified_customer_tariff", "revision": "t1",
            "all_in_confirmed": True, "fixed_cost_usd": "0",
            "price_per_action_usd": "2", "free_tariff_allowed": False,
        },
        "capacity": {
            "source": "verified_compatible_schedule", "revision": "s1",
            "available_profiles": 1, "actions_per_profile_day": 2, "project_limit": 60,
            "unique_targets": 40, "profile_capacities": [0, 40],
        },
    }
    owner.store.put(PLANNING_EVIDENCE_NAMESPACE, owner.project_id, evidence)
    before = _non_plan_state(owner.store)
    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        with monkeypatch.context() as read_only:
            _forbid_writes(read_only, owner.store)
            initial = _assert_no_effect(owner.client.get(f"{owner.path}/growth-plan"))
            preview = owner.preview(request)
        assert initial["quote"]["selected"] == preview["quote"]["selected"]
        assert preview["goal_event"] is preview["goal_revision"] is preview["quote"]["goal_event"] is None
        assert preview["quote"]["status"] == "tracking_required"
        assert preview["can_save"] is True
        assert not {"goal_required", "goal_selection_required"} & set(preview["diagnostics"])
        selected = preview["quote"]["selected"]
        assert (selected["profiles"], selected["actions"], selected["spend_usd"]) == (1, 40, "80")
        assert selected["expected_customers"] is selected["cac_usd"] is None
        assert preview["facts"]["goal_count"] is preview["facts"]["conversion_source"] is None
        assert preview["facts"]["sample_placements"] is preview["facts"]["sample_customers"] is None
        assert preview["facts"]["price_source"] == "verified_customer_tariff"
        saved = _assert_no_effect(owner.save(_save_body(preview, request=request)))
        assert saved["current_version"]["quote"] == preview["quote"]
        assert saved["current_version"]["goal_event"] is None
        assert saved["current_version"]["stale"] is False
    assert _non_plan_state(owner.store) == before

    # The price revision matters even when the numeric amount hasn't changed.
    owner.store.put(PLANNING_EVIDENCE_NAMESPACE, owner.project_id, {
        **evidence, "tariff": {**evidence["tariff"], "revision": "t2"},
    })
    assert owner.save(_save_body(preview, revision=1, request=request)).status_code == 409
    assert owner.preview(request)["current_version"]["stale"] is True


@pytest.mark.parametrize("restriction", [{"target_customers": 2}, {"max_cac_usd": "10"}])
def test_missing_goal_still_blocks_customer_and_cac_scenarios(make_owner, restriction):
    owner = make_owner(goal=False)
    request = {"days": 30, "budget_usd": "120", **restriction}
    preview = owner.preview(request)
    assert "goal_required" in preview["diagnostics"]
    assert preview["quote"] is None and not preview["can_save"]
    assert owner.save(_save_body(preview, request=request)).status_code == 409


@pytest.mark.parametrize("limit", [None, "10.001"])
def test_budget_preview_cannot_weaken_existing_max_cac(owner, limit):
    product = owner.store.get("product_intake", owner.product_id)
    product["product"]["max_cac"] = "10"
    owner.store.put("product_intake", owner.product_id, product)
    request = {"days": 30, "budget_usd": "120", "max_cac_usd": limit}
    preview = owner.preview(request)
    assert "configured_max_cac_required" in preview["diagnostics"]
    assert preview["quote"] is None and not preview["can_save"]
    assert owner.save(_save_body(preview, request=request)).status_code == 409
    stricter = owner.preview({**request, "max_cac_usd": "9"})
    assert stricter["quote"]["selected"] is None
    assert stricter["quote"]["status"] == "tracking_required"


def test_all_plan_routes_require_current_project_owner(owner, make_owner, monkeypatch):
    other = make_owner()
    preview = owner.preview()
    body = _save_body(preview)
    before = deepcopy(owner.store._payloads)

    def assert_denied(visitor, expected):
        assert visitor.get(f"{owner.path}/growth-plan").status_code == expected
        assert visitor.post(f"{owner.path}/growth-plan/preview", json=INPUT).status_code == expected
        assert visitor.post(f"{owner.path}/growth-plans", json=body).status_code == expected

    with monkeypatch.context() as guard:
        _forbid_writes(guard, owner.store)
        _forbid_external_calls(guard)
        assert_denied(TestClient(app), 401)
        assert_denied(other.client, 403)
    assert owner.store._payloads == before


@pytest.mark.parametrize("issue,expected", [("deleted", 404), ("expired", 401), ("token_mismatch", 403)])
def test_invalidated_access_is_rejected_without_cleanup_or_plan_writes(owner, monkeypatch, issue, expected):
    preview = owner.preview()
    body = _save_body(preview)
    if issue == "deleted":
        # Even if a partially cleaned project still has its account access row.
        owner.change_project(deleted_at=datetime.now(UTC).isoformat())
    elif issue == "expired":
        token = owner.client.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE)
        key = CustomerAccountService._session_key(token)
        row = owner.store.get(CUSTOMER_ACCOUNT_SESSION_NAMESPACE, key)
        owner.store.put(CUSTOMER_ACCOUNT_SESSION_NAMESPACE, key, {
            **row, "expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        })
    else:
        key = CustomerAccountService._project_access_key(owner.account_id, owner.project_id)
        row = owner.store.get(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, key)
        owner.store.put(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, key, {
            **row, "customer_token": "wrong-synthetic-token",
        })
    before = deepcopy(owner.store._payloads)
    with monkeypatch.context() as guard:
        _forbid_writes(guard, owner.store)
        _forbid_external_calls(guard)
        assert owner.client.get(f"{owner.path}/growth-plan").status_code == expected
        assert owner.client.post(f"{owner.path}/growth-plan/preview", json=INPUT).status_code == expected
        assert owner.save(body).status_code == expected
    assert owner.store._payloads == before


def test_save_is_explicit_immutable_version_and_changes_only_plan_namespaces(owner, monkeypatch):
    preview = owner.preview()
    assert preview["current_version"] is None
    assert not owner.store.list_namespace(VERSION_NAMESPACE)
    saved_body = _save_body(preview)
    before = _non_plan_state(owner.store)
    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        saved = _assert_no_effect(owner.save(saved_body))
    assert _non_plan_state(owner.store) == before
    first = saved["current_version"]
    assert first["revision"] == 1
    assert first["snapshot_hash"] == preview["snapshot_hash"]
    assert first["request"]["budget_usd"] == INPUT["budget_usd"]
    assert first["stale"] is False
    after_first = deepcopy(owner.store._payloads)
    with monkeypatch.context() as guard:
        _forbid_writes(guard, owner.store)
        replay = _assert_no_effect(owner.save(saved_body))
    assert replay["current_version"] == first
    assert owner.store._payloads == after_first
    assert len(owner.store.list_namespace(VERSION_NAMESPACE)) == 1

    conflict = owner.save({**saved_body, "idempotency_key": uuid4().hex})
    assert conflict.status_code == 409
    assert owner.store._payloads == after_first
    conflict = owner.save({**saved_body, "days": 31})
    assert conflict.status_code == 409
    assert owner.store._payloads == after_first

    new_request = {**INPUT, "budget_usd": "50"}
    updated_preview = owner.preview(new_request)
    updated = owner.save(_save_body(updated_preview, revision=1, request=new_request))
    assert updated.status_code == 200, updated.text
    assert updated.json()["current_version"]["revision"] == 2
    assert _non_plan_state(owner.store) == before
    assert len(owner.store.list_namespace(VERSION_NAMESPACE)) == 2
    original = [r for r in owner.store.list_namespace(VERSION_NAMESPACE) if r["revision"] == 1][0]
    assert original == after_first[(VERSION_NAMESPACE, f"{owner.project_id}:{owner.product_id}:1")]
    assert owner.client.get(f"{owner.path}/growth-plan").json()["current_version"]["revision"] == 2


def test_stale_preview_after_goal_change_cannot_be_saved(owner):
    preview = owner.preview()
    body = _save_body(preview)
    owner.set_goal("SIGNUP")
    before = deepcopy(owner.store._payloads)
    rejected = owner.save(body)
    assert rejected.status_code == 409, rejected.text
    assert owner.store._payloads == before
    assert owner.preview()["goal_event"] == "SIGNUP"


def test_saved_version_becomes_stale_and_exact_retry_never_overwrites_it(owner):
    preview = owner.preview()
    body = _save_body(preview)
    assert owner.save(body).status_code == 200
    owner.set_goal("SIGNUP")
    before = deepcopy(owner.store._payloads)
    current = owner.client.get(f"{owner.path}/growth-plan").json()
    assert current["goal_event"] == "SIGNUP"
    assert current["current_version"]["revision"] == 1
    assert current["current_version"]["stale"] is True
    replay = owner.save(body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["current_version"]["revision"] == 1
    assert replay.json()["current_version"]["stale"] is True
    assert owner.store._payloads == before


@pytest.mark.parametrize("change", ["key_rotation", "budget_limit", "product_facts", "publisher_pause"])
def test_changed_snapshot_facts_do_not_accept_old_preview(owner, change):
    if change == "key_rotation":
        DistributionEventKeyService(owner.store).create(owner.product_id)
    elif change == "budget_limit":
        owner.store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, uuid4().hex, {
            "project_id": owner.project_id, "amount_cents": 10000, "state": "PAID",
        })
    preview = owner.preview()
    if change == "key_rotation":
        DistributionEventKeyService(owner.store).rotate(owner.product_id)
    elif change == "budget_limit":
        owner.store.put(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, owner.project_id, {
            "project_id": owner.project_id, "limit_cents": 2500,
        })
    elif change == "product_facts":
        intake = owner.store.get("product_intake", owner.product_id)
        owner.store.put("product_intake", owner.product_id, {
            **intake,
            "product": {**intake["product"], "description": "Materially changed product description."},
        })
    else:
        owner.change_project(channel_preferences={"TELEGRAM": "OFF"})
    before = deepcopy(owner.store._payloads)
    response = owner.save(_save_body(preview))
    assert response.status_code == 409, response.text
    assert owner.store._payloads == before


def test_expired_and_tampered_preview_cannot_be_saved(owner):
    preview = owner.preview()
    stale = _save_body(preview)
    stale["as_of"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    altered = {**_save_body(preview), "budget_usd": "30"}
    before = deepcopy(owner.store._payloads)
    for body in (stale, altered):
        response = owner.save(body)
        assert response.status_code == 409, response.text
        assert owner.store._payloads == before


@pytest.mark.parametrize("patch", [
    {"days": 0},
    {"days": 1000000},
    {"budget_usd": -1},
    {"budget_usd": "-0.01"},
    {"budget_usd": "NaN"},
    {"budget_usd": "1e1000000"},
    {"target_customers": 1.5},
    {"target_customers": True},
    {"target_customers": 0},
    {"confirm_autonomous_spend": True},
    {"goal_event": "VISIT"},
    {"tariff": {"all_in_confirmed": True, "price_per_action_usd": "0"}},
    {"capacity": {"available_profiles": 20, "unique_targets": 500}},
    {"operational_revision": "forged"},
    {"account_id": str(uuid4())},
])
def test_invalid_or_authorizing_input_is_rejected_without_side_effects(owner, patch):
    before = deepcopy(owner.store._payloads)
    response = owner.client.post(f"{owner.path}/growth-plan/preview", json={**INPUT, **patch})
    assert response.status_code == 422, response.text
    assert owner.store._payloads == before


def test_no_budget_or_target_returns_missing_requirements_without_save(owner):
    request = {**INPUT, "budget_usd": None, "target_customers": None}
    preview = owner.preview(request)
    assert preview["quote"] is None
    assert preview["can_save"] is False
    before = deepcopy(owner.store._payloads)
    response = owner.save(_save_body(preview, request=request))
    assert response.status_code == 409, response.text
    assert owner.store._payloads == before


def test_synthetic_complete_fact_quote_is_separate_from_wallet_and_never_authorizes(owner, monkeypatch):
    """Only this test substitutes proven planning inputs; the route, wallet and save are real."""
    owner.store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, uuid4().hex, {
        "project_id": owner.project_id, "amount_cents": 10000, "state": "PAID",
    })
    owner.store.put(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, owner.project_id, {
        "project_id": owner.project_id, "limit_cents": 5000,
    })
    issue = DistributionEventKeyService(owner.store).create(UUID(owner.product_id))
    credential_row = owner.store.get(DISTRIBUTION_EVENT_KEY_NAMESPACE, owner.product_id)
    capture = plan_routes.ProjectGrowthSnapshotService.capture
    evidence_expiry = datetime.now(UTC) + timedelta(minutes=3)

    def calibrated_capture(adapter, *args, **kwargs):
        snapshot = capture(adapter, *args, **kwargs)
        return replace(
            snapshot,
            planning=PlanningSnapshot(
                available_profiles=3,
                actions_per_profile_day=1,
                unique_targets=40,
                project_limit=90,
                fixed_cost_usd="0",
                price_per_action_usd="2",
                customers_per_action="0.2",
                measurement_status=MeasurementStatus.RELIABLE,
            ),
            diagnostics=(),
            planning_evidence_valid_until=evidence_expiry.isoformat(),
        )

    monkeypatch.setattr(plan_routes.ProjectGrowthSnapshotService, "capture", calibrated_capture)
    before = deepcopy(owner.store._payloads)
    non_plan = _non_plan_state(owner.store)
    with monkeypatch.context() as guard:
        _forbid_writes(guard, owner.store)
        _forbid_external_calls(guard)
        response = owner.client.post(f"{owner.path}/growth-plan/preview", json=INPUT)
        preview = _assert_no_effect(response)
    assert owner.store._payloads == before
    assert preview["quote"]["status"] == "ready"
    selected = preview["quote"]["selected"]
    assert selected["profiles"] == 2
    assert selected["actions"] == 40
    assert Decimal(selected["spend_usd"]) == Decimal("80")
    assert Decimal(selected["expected_customers"]) == Decimal("8")
    # Solving the planning scenario doesn't truncate its theoretical spend to
    # cash in the wallet, and can't increase the real budget or authorize spend.
    assert Decimal(preview["wallet"]["funded_usd"]) == Decimal("100")
    assert Decimal(preview["wallet"]["spendable_usd"]) == Decimal("50")
    assert Decimal(selected["spend_usd"]) > Decimal(preview["wallet"]["spendable_usd"])
    assert "wallet_spendable_shortfall" in preview["diagnostics"]
    assert "wallet_launch_limit_shortfall" in preview["diagnostics"]
    assert datetime.fromisoformat(preview["expires_at"]) == evidence_expiry

    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        saved_response = owner.save(_save_body(preview))
        saved = _assert_no_effect(saved_response)
    assert saved["current_version"]["quote"] == preview["quote"]
    assert saved["wallet"] == preview["wallet"]
    assert _non_plan_state(owner.store) == non_plan
    for secret in (issue.event_key, credential_row["key_digest"], issue.key_hint):
        assert secret not in response.text
        assert secret not in saved_response.text
        assert all(secret not in str(owner.store.list_namespace(ns)) for ns in PLAN_NAMESPACES)


def test_strictest_confirmed_cap_wins_across_product_project_and_mandate(owner):
    record = owner.store.get("product_intake", owner.product_id)
    record["product"]["max_cac"] = "7"
    owner.store.put("product_intake", owner.product_id, record)
    owner.change_project(autopilot_spend_confirmed=False, autopilot_target_max_cac=4)

    def default_cap():
        return _assert_no_effect(owner.client.get(f"{owner.path}/growth-plan"))["request"]["max_cac_usd"]

    assert default_cap() == "7"
    owner.change_project(autopilot_spend_confirmed=True)
    assert default_cap() == "4"
    owner.store.put("growth_mandate", owner.product_id, {
        "product_id": owner.product_id, "status": "ACTIVE", "target_max_cac": 3,
    })
    assert default_cap() == "3"
    owner.change_project(autopilot_pause_reason="CUSTOMER")
    assert "project_paused" in owner.preview({"days": 30, "budget_usd": "5"})["diagnostics"]
