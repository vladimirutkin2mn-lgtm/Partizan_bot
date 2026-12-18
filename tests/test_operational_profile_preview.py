"""Managed P2 → P5. At no point does a hypothetical schedule grant permission."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from test_customer_growth_plan import _assert_no_effect, _forbid_external_calls, _forbid_writes, _save_body
from test_customer_growth_plan import make_owner as make_owner
from test_project_growth_supply import REQUEST, make_managed_owner
from test_project_profile_allocation import COMMUNITY, REQ
from test_project_profile_strategy import _spec

import app.project_profile_allocation_routes as routes
from app.community_catalog import CommunityCatalog, FactAttributes
from app.config import get_settings
from app.main import app
from app.operator_auth import OPERATOR_KEY_HEADER
from app.project_profile_allocation import (
    CAPACITY_NAMESPACE,
    preview_profile_allocation,
    save_reviewed_allocation,
)
from app.project_profile_strategy import (
    StrategyConflict,
    StrategyVersionStore,
    resolve_strategy_plan,
)


@pytest.fixture
def reviewed(make_owner, monkeypatch, request):
    owner, config, settings, start = make_managed_owner(make_owner, monkeypatch)
    if getattr(request, "param", None) == "stale_late":
        # This profile cannot publish. Its distant slot must not extend the
        # permission horizon required for the two verified profiles.
        config["valid_until"] = (start + timedelta(minutes=40)).isoformat()
        config["accounts"][-1].update(
            session_revision=42, slots=[(start + timedelta(minutes=30)).isoformat()],
        )
        settings.project_growth_supply_json = SecretStr(json.dumps(config))
    quote = owner.preview(REQUEST)
    assert quote["goal_event"] is None
    assert quote["quote"]["selected"]["profiles"] == 2
    _assert_no_effect(owner.save(_save_body(quote, request=REQUEST)))
    now = datetime.now(UTC)
    context, _, _ = resolve_strategy_plan(
        owner.store, owner.project_id, config["segment_id"], expected_plan_revision=1, now=now,
    )
    assert context.goal_event is context.goal_revision is None
    assert not owner.store.get(CAPACITY_NAMESPACE, context.project_id)
    # A human-reviewed hypothesis is chosen after sizing the pool. No result
    # selection, imported conversion or manually seeded P5 capacity record.
    spec = _spec(
        method=config["method"], filters=FactAttributes(languages=("en",), markets=("US",)),
        valid_until=now + timedelta(hours=1), success_criterion="Confirmed placements",
        event_path="Record the publication receipt",
    )
    StrategyVersionStore(owner.store).save_reviewed(
        context, spec, expected_revision=0, idempotency_key="review-budget", now=now,
    )
    settings.operator_api_key = SecretStr("synthetic-operator")
    settings.operator_auth_required = True
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: owner.store)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    return owner, config, settings


def _scope(owner, config):
    return dict(
        project_id=UUID(owner.project_id), expected_plan_revision=1,
        segment_id=UUID(config["segment_id"]), requirement=REQ,
        candidates=(), now=datetime.now(UTC),
    )


@pytest.mark.parametrize("reviewed", ["normal", "stale_late"], indirect=True)
def test_budget_to_operator_preview_without_manual_capacity_or_tracking(reviewed, monkeypatch):
    owner, config, settings = reviewed
    before = deepcopy(owner.store._payloads)
    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        _forbid_writes(guard, owner.store)
        response = owner.client.post(
            f"/v1/operator/profile-allocation/{owner.project_id}/preview",
            headers={OPERATOR_KEY_HEADER: settings.operator_api_key.get_secret_value()},
            json={
                "segment_id": config["segment_id"], "expected_plan_revision": 1, "language": "en",
                "market": "US", "formats": ["COMMENT"], "candidates": [],
            },
        )
    assert response.status_code == 200, response.text
    summary = response.json()
    assert summary["quote_status"] == "tracking_required"
    assert summary["selected_profiles"] == 2
    assert summary["allocation_authorized"] is summary["execution_authorized"] is False
    assert summary["schedule_is_hypothetical"] is True
    assert summary["paid_searches"] == summary["evaluated"] == 0
    expected = [0, 1, 2] if config["accounts"][-1]["session_revision"] else [0, 1, 2, 2]
    assert [v["scheduled_actions"] for v in summary["options"]] == expected
    assert summary["options"][2]["spend_usd"] == "4"
    assert summary["options"][2]["expected_customers"] is None
    for hidden in (config["accounts"][0]["account_id"], config["reviewed_by"],
                   str(COMMUNITY.peer_id), "fixture_v1"):
        assert hidden not in response.text

    with pytest.raises(ValueError, match="ALLOCATION_REVIEW_NOT_READY"):
        save_reviewed_allocation(
            owner.store, settings, **_scope(owner, config), expected_revision=0,
            expected_snapshot_hash=summary["snapshot_hash"], reviewer_id=uuid4(),
        )
    assert before == owner.store._payloads


@pytest.mark.parametrize("change", ["tariff", "permissions", "goal", "config"])
def test_operational_projection_cannot_outlive_input_change(reviewed, change):
    owner, config, settings = reviewed
    if change == "tariff":
        config["tariff"]["price_per_action_usd"] = "3"
        settings.project_growth_supply_json = SecretStr(json.dumps(config))
    elif change == "permissions":
        CommunityCatalog(owner.store).revoke_permission("license", expected_revision=1, now=datetime.now(UTC))
    elif change == "goal":
        owner.set_goal()
    elif change == "config":
        settings.project_growth_supply_json = None
    with pytest.raises(StrategyConflict, match="GROWTH_PLAN_STALE"):
        preview_profile_allocation(owner.store, settings, **_scope(owner, config))
