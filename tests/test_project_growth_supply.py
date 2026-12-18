"""Isolated P2 → P3/P4 → P5 budget forecast with no selected goal or result key."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_customer_growth_plan import (
    _assert_no_effect,
    _forbid_external_calls,
    _forbid_writes,
    _non_plan_state,
    _save_body,
)
from test_customer_growth_plan import make_owner as make_owner
from test_project_profile_allocation import CANDIDATES, COMMUNITY, CONFIG, _pool_account

import app.project_growth_supply as supply
from app.account_pool_store import SESSION_NAMESPACE
from app.community_catalog import CommunityCatalog, FactAttributes, FitAssessment, FitContext
from app.community_targets import AccountIdentity, CommunityTargets
from app.config import Settings
from app.product_revisions import product_revision
from app.project_profile_assignments import BINDINGS, CLAIMS
from app.telegram_audience_decisions import audience_fingerprint

REQUEST = {"days": 30, "budget_usd": "120"}


def make_managed_owner(make_owner, monkeypatch):
    owner = make_owner(goal=False)
    owner.change_project(
        channel_preferences={"TELEGRAM": "RESEARCH_ONLY"},
        channel_publisher_modes={"TELEGRAM": "PARTIZAN_MANAGED"},
    )
    store = owner.store
    now = datetime.now(UTC) - timedelta(seconds=1)
    end = now + timedelta(minutes=20)
    revision = product_revision(store.get("product_intake", owner.product_id)["product"])
    segment = {"id": str(uuid4()), "product_id": owner.product_id, "title": "Developers"}
    store.put("icp_generation", owner.product_id, {
        "product_id": owner.product_id, "product_revision_id": revision, "icps": [segment],
    })
    catalog = CommunityCatalog(store)
    catalog.set_permission(
        "license", source_revision="v1", source_kind="INDEPENDENT_LICENSED", scope="PROJECT",
        project_id=owner.project_id, purposes=("STORE", "REUSE"), basis_id="fixture",
        expires_at=end, expected_revision=0, now=now,
    )
    facts = catalog.put_facts(
        COMMUNITY, project_id=owner.project_id, source_id="license", source_revision="v1",
        attributes=FactAttributes(languages=("en",), markets=("US",)), method="fixture_v1",
        verified_at=now, expires_at=end, expected_revision=0, now=now,
    )
    catalog.record_fit(
        FitContext(owner.project_id, owner.product_id, revision, segment["id"],
                   audience_fingerprint([segment]), COMMUNITY, facts.revision),
        method="fixture_v1", assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True, ttl=timedelta(minutes=20), expected_revision=0, now=now,
    )
    accounts = []
    for native, post in zip((520001, 520002, 520003), (*CANDIDATES[:2], CANDIDATES[0]), strict=True):
        account, session = _pool_account(store, native)
        store.put(SESSION_NAMESPACE, session, {
            **store.get(SESSION_NAMESPACE, session), "last_checked_at": now.isoformat(),
        })
        accounts.append({
            "account_id": account, "native_id": native, "account_revision": 0, "session_revision": 0,
            "slots": [(now + timedelta(minutes=5)).isoformat()],
        })
        CommunityTargets(store).record_access(
            AccountIdentity(native), post, read_state="ALLOWED", write_state="ALLOWED",
            checked_at=now, expires_at=end, expected_revision=0,
        )
    config = {
        "project_id": owner.project_id, "product_id": owner.product_id, "product_revision": revision,
        "segment_id": segment["id"], "segment_revision": audience_fingerprint([segment]),
        "approved": True, "reviewed_by": str(uuid4()), "revision": 1,
        "observed_at": now.isoformat(), "valid_until": end.isoformat(),
        "language": "en", "market": "US", "formats": ["COMMENT"], "method": "fixture_v1",
        "daily_limit": 3, "accounts": accounts, "community_limits": {COMMUNITY.key: 3},
        "tariff": {"source": "verified_customer_tariff", "revision": "retail-v1", "all_in_confirmed": True,
                   "fixed_cost_usd": "0", "price_per_action_usd": "2", "free_tariff_allowed": False},
    }
    settings = Settings(
        _env_file=None, account_pool_enabled=True, account_pool_telegram_applications=CONFIG,
        community_catalog_preview_enabled=True, profile_allocation_preview_enabled=True,
        project_growth_supply_json=SecretStr(json.dumps(config)),
    )
    monkeypatch.setattr(supply, "get_settings", lambda: settings)
    return owner, config, settings, now


@pytest.fixture
def managed(make_owner, monkeypatch):
    return make_managed_owner(make_owner, monkeypatch)


def test_managed_budget_http_no_connection_goal_strategy_or_authorization(managed, monkeypatch):
    owner, config, settings, _ = managed
    before = _non_plan_state(owner.store)
    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        _forbid_writes(guard, owner.store)
        preview = owner.preview(REQUEST)
    assert preview["goal_event"] is preview["facts"]["conversion_source"] is None
    assert "managed_forecast_only" in preview["diagnostics"]
    assert preview["expires_at"] == config["accounts"][0]["slots"][0]
    assert preview["execution_authorized"] is False
    quote = preview["quote"]
    assert quote["status"] == "tracking_required"
    assert [opt["actions"] for opt in quote["options"]] == [0, 1, 2, 2]
    assert quote["selected"]["profiles"] == 2
    assert quote["selected"]["spend_usd"] == "4"
    assert quote["selected"]["expected_customers"] is quote["selected"]["cac_usd"] is None
    assert preview["can_save"] and _non_plan_state(owner.store) == before
    saved = _assert_no_effect(owner.save(_save_body(preview, request=REQUEST)))
    assert _non_plan_state(owner.store) == before
    assert saved["current_version"]["stale"] is False
    for private in (config["reviewed_by"], config["accounts"][0]["account_id"], COMMUNITY.key,
                    "opaque-synthetic", "fixture_v1", "retail-v1"):
        assert private not in json.dumps([preview, saved])
        assert private not in repr(settings)
    assert "project_growth_supply_json" not in settings.model_dump()


def test_revoked_grant_cannot_reuse_a_quote(managed):
    owner, _, _, _ = managed
    preview = owner.preview(REQUEST)
    CommunityCatalog(owner.store).revoke_permission("license", expected_revision=1, now=datetime.now(UTC))
    assert owner.save(_save_body(preview, request=REQUEST)).status_code == 409
    assert owner.preview(REQUEST)["quote"]["selected"]["actions"] == 0


@pytest.mark.parametrize("flag", [
    "account_pool_enabled", "community_catalog_preview_enabled", "profile_allocation_preview_enabled",
])
def test_each_gate_disables_forecast(managed, flag):
    owner, _, settings, _ = managed
    setattr(settings, flag, False)
    assert owner.preview(REQUEST)["quote"]["selected"] is None


@pytest.mark.parametrize("invalid", [
    "expired", "project", "segment", "fee_only", "invalid_price", "duplicate", "wrong_scope", "disabled",
    "unapproved", "bad_duration", "unknown_config", "null_config",
])
def test_invalid_window_has_no_fallback_price_or_capacity(managed, invalid):
    owner, config, settings, now = managed
    if invalid == "expired":
        config["valid_until"] = now.isoformat()
    elif invalid == "project":
        config["project_id"] = str(uuid4())
    elif invalid == "segment":
        config["segment_revision"] = "b" * 64
    elif invalid == "fee_only":
        config["tariff"]["all_in_confirmed"] = False
    elif invalid == "invalid_price":
        config["tariff"]["price_per_action_usd"] = "0"
    elif invalid == "duplicate":
        config["accounts"][1] = deepcopy(config["accounts"][0])
    elif invalid == "wrong_scope":
        owner.change_project(channel_publisher_modes={"TELEGRAM": "CLIENT_OWNED"})
    elif invalid == "disabled":
        owner.change_project(channel_preferences={"TELEGRAM": "OFF"})
    elif invalid == "unapproved":
        config["approved"] = False
    elif invalid == "bad_duration":
        config["valid_until"] = (now + timedelta(days=2)).isoformat()
    elif invalid == "unknown_config":
        config["conversion"] = {"rate": "1"}
    settings.project_growth_supply_json = None if invalid == "null_config" else SecretStr(json.dumps(config))
    response = owner.preview(REQUEST)
    assert (response["quote"] or {}).get("selected") is None
    assert response["facts"]["price_source"] != "verified_customer_tariff"


@pytest.mark.parametrize("change", ["ban", "foreign_binding", "seen", "limit", "claim", "expired_slot"])
def test_pool_scope_and_shared_capacity_cannot_be_bypassed(managed, change):
    owner, config, settings, now = managed
    targets = CommunityTargets(owner.store)
    if change == "ban":
        targets.record_restriction(
            restriction_id=uuid4(), scope="ACCOUNT", community=COMMUNITY, candidate=CANDIDATES[0],
            project_id=owner.project_id, account=AccountIdentity(520001),
            reason_code="WRITE_FORBIDDEN", source="PROVIDER", observed_at=now,
        )
    elif change == "foreign_binding":
        owner.store.put(BINDINGS, "TELEGRAM:520002", {"project_id": str(uuid4())})
    elif change == "seen":
        targets.record_history(owner.project_id, CANDIDATES[0], status="PROCESSED", receipt_id=uuid4())
    elif change == "limit":
        owner.store.put("customer_telegram_automation_authorization", owner.project_id, {
            "project_id": owner.project_id, "status": "ENABLED", "max_publishes_per_day": 1,
            "authorized_at": now.isoformat(),
        })
    elif change == "claim":
        owner.store.put(CLAIMS, str(uuid4()), {
            "project_id": owner.project_id, "status": "UNKNOWN", "native_key": "TELEGRAM:520001",
            "slot_at": now.isoformat(), "target_key": targets.resolve(owner.project_id, CANDIDATES[0]).key,
            "community_key": COMMUNITY.key,
        })
    elif change == "expired_slot":
        config["accounts"][1]["slots"] = [now.isoformat()]
        settings.project_growth_supply_json = SecretStr(json.dumps(config))
    quote = owner.preview(REQUEST)["quote"]
    assert quote["selected"]["actions"] == 1
    assert quote["selected"]["profiles"] == 1


@pytest.mark.parametrize(("budget", "limit"), [("4", 3), ("120", 2)])
def test_previous_window_usage_reduces_budget_and_community_quota(managed, budget, limit):
    owner, config, settings, now = managed
    config["community_limits"][COMMUNITY.key] = limit
    settings.project_growth_supply_json = SecretStr(json.dumps(config))
    owner.store.put(CLAIMS, str(uuid4()), {
        "project_id": owner.project_id, "status": "SIMULATED_CONFIRMED", "native_key": "TELEGRAM:520001",
        "slot_at": (now - timedelta(days=2)).isoformat(), "target_key": "another-post",
        "community_key": COMMUNITY.key,
    })
    response = owner.preview({**REQUEST, "budget_usd": budget})
    assert "prior_placements_reserved" in response["diagnostics"]
    selected = response["quote"]["selected"]
    assert selected["actions"] == 1
    assert selected["spend_usd"] == "2"
    assert selected["unspent_usd"] == str(int(budget) - 4)


@pytest.mark.parametrize(("change", "reason"), [
    ("pause", "project_paused"),
    ("goal", "goal_selection_invalid"),
    ("project_cap", "configured_max_cac_required"),
    ("mandate", "configured_max_cac_required"),
    ("invalid_cap", "configured_max_cac_invalid"),
])
def test_old_budget_quote_cannot_bypass_owner_controls(managed, change, reason):
    owner, _, _, _ = managed
    original = owner.preview(REQUEST)
    assert original["quote"]["selected"]["actions"] == 2
    if change == "pause":
        owner.change_project(autopilot_pause_reason="CUSTOMER")
    elif change == "goal":
        owner.store.put("customer_results_connection", owner.product_id, {"revision": "bad"})
    elif change == "mandate":
        owner.store.put("growth_mandate", owner.product_id, {
            "product_id": owner.product_id, "status": "ACTIVE", "target_max_cac": 5,
        })
    else:
        owner.change_project(
            autopilot_spend_confirmed=True, autopilot_target_max_cac=5 if change == "project_cap" else "bad",
        )
    assert owner.save(_save_body(original, request=REQUEST)).status_code == 409
    fresh = owner.preview(REQUEST)
    assert reason in fresh["diagnostics"]
    assert fresh["quote"] is None and not fresh["can_save"]
    assert owner.save(_save_body(fresh, request=REQUEST)).status_code == 409
    if change in {"project_cap", "mandate"}:
        assert reason in owner.preview({**REQUEST, "max_cac_usd": "6"})["diagnostics"]


@pytest.mark.parametrize(("age", "expected"), [(23 * 60 + 56, 1), (23 * 60 + 54, 0)])
def test_quota_uses_time_of_earliest_compatible_slot(managed, age, expected):
    owner, config, settings, now = managed
    config["daily_limit"] = 1
    settings.project_growth_supply_json = SecretStr(json.dumps(config))
    owner.store.put(CLAIMS, str(uuid4()), {
        "project_id": owner.project_id, "status": "SIMULATED_CONFIRMED", "native_key": "TELEGRAM:520001",
        "slot_at": (now - timedelta(minutes=age)).isoformat(), "target_key": "earlier-post",
        "community_key": COMMUNITY.key,
    })
    assert owner.preview(REQUEST)["quote"]["selected"]["actions"] == expected
