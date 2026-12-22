"""Assigned customer senders share formats, never authorisation or saved texts."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import test_telegram_group_review_end_to_end as fixture
from fastapi.testclient import TestClient
from test_autonomous_opportunity_refresh_adaptive import _icps, _mandate
from test_telegram_group_review_end_to_end import GROUP_URL, _saved_group, _saved_project

from app import autonomous_opportunity_refresh as refresh
from app.autonomy_service import growth_mandate_service
from app.customer_telegram_rollout import _ensure_customer_identity
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_play_service import distribution_play_service
from app.distribution_schemas import AudienceDistributionMapView
from app.distribution_types import DistributionActionType
from app.main import app
from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
from app.telegram_client_publishing import CustomerTelegramClientPublishError
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_processed_targets import (
    processed_telegram_target_keys,
    processed_telegram_targets_by_identity,
    telegram_target_key,
)
from app.telegram_sender_formats import (
    CONNECTION,
    FORMATS,
    GRANT,
    IDENTITY,
    LEGACY_FORMATS,
    LEGACY_SCOPE,
    LEGACY_SOURCE,
    MANDATE,
    PROJECT,
    REVIEWED_SCOPE,
    SLOT,
    reconcile_reviewed_sender,
    require_reviewed_sender,
    reviewed_eligibility,
)


def legacy_sender(store, project_id, product, user):
    sender, slot = str(uuid4()), str(uuid4())
    store.put(IDENTITY, sender, {
        "id": sender, "platform": "TELEGRAM", "theme": "Fixture", "status": "ACTIVE",
        "public_positioning": "Comment and chat", "profile_config": {
            "publisher_mode": "CLIENT_OWNED", "customer_project_id": str(project_id),
            "telegram_user_id": user, "rollout_scope": LEGACY_SCOPE, "conversion_profile_verified": True,
        }, "eligibility": deepcopy(LEGACY_FORMATS),
    })
    store.put(SLOT, slot, {
        "id": slot, "product_id": str(product.id), "platform": "TELEGRAM",
        "distribution_identity_id": sender, "status": "ACTIVE",
        "metadata": {"source": LEGACY_SOURCE, "customer_project_id": str(project_id)},
    })
    return sender, slot


def workspace(store, user, language="ru"):
    project = uuid4()
    product = SimpleNamespace(id=uuid4(), status="CONFIRMED", name="Example", language=language)
    key, pid = str(project), str(product.id)
    mandate = _mandate(product.id).model_copy(
        update={"allowed_actions": [DistributionActionType(a) for a in FORMATS]}
    )
    store.put(MANDATE, pid, mandate.model_dump(mode="json"))
    store.put(PROJECT, key, {
        "id": key, "product_id": pid, "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    reference = f"CUSTOMER_TELEGRAM_SESSION_{user}"
    store.put("provider_secret", reference, {"reference": reference, "ciphertext": "synthetic"})
    store.put(CONNECTION, key, {
        "project_id": key, "status": "ACTIVE", "telegram_user_id": user, "secret_reference": reference,
    })
    store.put(GRANT, key, {
        "project_id": key, "status": "ENABLED", "allow_community_joins": False, "max_publishes_per_day": 2,
        "authorized_at": datetime.now(UTC).isoformat(),
    })
    return project, product, mandate


def test_upgrade_multiple_senders_exactly_once_and_preserve_explicit_revocation():
    store = MemoryRuntimeStateStore()
    first = workspace(store, 1001)
    a, slot = legacy_sender(store, *first[:2], 1001)
    other = workspace(store, 2089, "en")
    b, _ = legacy_sender(store, *other[:2], 2089)
    before = deepcopy(store._payloads)
    assert reconcile_reviewed_sender(store, *first)
    assert not reconcile_reviewed_sender(store, *first)
    assert store.get(IDENTITY, b) == before[IDENTITY, b]
    assert reconcile_reviewed_sender(store, *other)
    for sender in (a, b):
        row = store.get(IDENTITY, sender)
        assert row["profile_config"] == {
            **before[IDENTITY, sender]["profile_config"], "rollout_scope": REVIEWED_SCOPE,
        }
        assert row["eligibility"] == reviewed_eligibility()
    assert store.get(SLOT, slot) == before[SLOT, slot]
    assert set(store._payloads) == set(before)
    assert all(store.get(*key) == raw for key, raw in before.items() if key[0] != IDENTITY)
    # Reverting the allowlist after the migration must never grant the formats again.
    store.put(IDENTITY, a, {**store.get(IDENTITY, a), "eligibility": LEGACY_FORMATS})
    assert not reconcile_reviewed_sender(store, *first)
    assert store.get(IDENTITY, a)["eligibility"] == LEGACY_FORMATS


@pytest.mark.parametrize("case", [
    "automatic", "paused", "disabled", "other_owner", "foreign", "conflict", "disconnected",
    "expired", "revoked", "operator", "narrow", "grant", "stale", "cancelled", "pool", "race",
    "session", "ban", "reserved", "unverified", "narrow_mandate", "no_limit",
])
def test_reconciliation_does_not_grant_or_reassign_missing_rights(case, monkeypatch):
    store = MemoryRuntimeStateStore()
    project, product, mandate = workspace(store, 1001)
    a, slot = legacy_sender(store, project, product, 1001)
    key, pid = str(project), str(product.id)

    def patch(namespace, item, **fields):
        store.put(namespace, item, {**store.get(namespace, item), **fields})

    if case == "automatic":
        patch(PROJECT, key, telegram_review_policy="AUTOMATIC")
    elif case == "paused":
        patch(PROJECT, key, autopilot_pause_reason="OWNER")
    elif case == "disabled":
        patch(PROJECT, key, channel_preferences={"TELEGRAM": "OFF"})
    elif case == "other_owner":
        new = str(uuid4())
        store.put(PROJECT, new, {"id": new, "product_id": pid})
    elif case == "foreign":
        patch(CONNECTION, key, telegram_user_id=1010)
    elif case == "conflict":
        legacy_sender(store, project, product, 1001)
    elif case == "disconnected":
        patch(CONNECTION, key, status="DISCONNECTED")
    elif case == "expired":
        patch(SLOT, slot, ends_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    elif case == "revoked":
        patch(IDENTITY, a, status="RETIRED")
    elif case == "operator":
        patch(SLOT, slot, metadata={"source": "manual", "customer_project_id": key})
    elif case == "narrow":
        patch(IDENTITY, a, eligibility={"allowed_actions": ["COMMENT"]})
    elif case == "grant":
        patch(GRANT, key, status="REVOKED")
    elif case == "stale":
        patch(MANDATE, pid, version=mandate.version + 1)
    elif case == "cancelled":
        patch(SLOT, slot, status="CANCELLED")
    elif case == "pool":
        store.put("pool_native_index", "TELEGRAM:1001", {"account_id": "private"})
    elif case == "session":
        store.delete("provider_secret", store.get(CONNECTION, key)["secret_reference"])
    elif case == "ban":
        store.put("community_restriction_v1", "ban", {
            "account_key": "TELEGRAM:1001", "reason_code": "ACCOUNT_BANNED", "status": "ACTIVE",
        })
    elif case == "reserved":
        store.put("profile_bindings_v1", "TELEGRAM:1001", {"project_id": str(uuid4())})
    elif case == "unverified":
        patch(GRANT, key, authorized_at=None)
    elif case == "narrow_mandate":
        mandate = _mandate(product.id)
        store.put(MANDATE, pid, mandate.model_dump(mode="json"))
    elif case == "no_limit":
        patch(GRANT, key, max_publishes_per_day=0)
    elif case == "race":
        change = store.replace_snapshots

        def race(rows):
            patch(CONNECTION, key, telegram_user_id=2001)
            return change(rows)

        monkeypatch.setattr(store, "replace_snapshots", race)
    before = deepcopy(store._payloads)
    assert not reconcile_reviewed_sender(store, project, product, mandate)
    if case == "race":
        before[CONNECTION, key]["telegram_user_id"] = 2001
    assert store._payloads == before


@pytest.mark.parametrize("action", ["REPLY", "STANDALONE_POST"])
def test_new_customer_loses_group_permission_on_session_or_policy_change(action):
    store = MemoryRuntimeStateStore()
    project, product, mandate = workspace(store, 1104, "en")
    assert reconcile_reviewed_sender(store, project, product, mandate)
    assert not reconcile_reviewed_sender(store, project, product, mandate)
    [sender], [slot] = store.list_namespace(IDENTITY), store.list_namespace(SLOT)
    assert sender["eligibility"] == reviewed_eligibility()
    assert slot["distribution_identity_id"] == sender["id"]
    draft = SimpleNamespace(
        distribution_identity_id=UUID(sender["id"]), campaign_slot_id=UUID(slot["id"]), action_type=action,
    )
    connected = store.get(CONNECTION, str(project))
    require_reviewed_sender(store, project, product.id, draft, connected)
    for namespace, key, patch in (
        (GRANT, str(project), {"status": "REVOKED"}),
        (PROJECT, str(project), {"telegram_review_policy": "AUTOMATIC"}),
        (CONNECTION, str(project), {"secret_reference": "different"}),
        (SLOT, slot["id"], {"status": "CANCELLED"}),
        (IDENTITY, sender["id"], {"eligibility": LEGACY_FORMATS}),
    ):
        before = store.get(namespace, key)
        store.put(namespace, key, {**before, **patch})
        with pytest.raises(CustomerTelegramClientPublishError):
            require_reviewed_sender(store, project, product.id, draft, connected)
        store.put(namespace, key, before)


def test_new_setup_keeps_one_assigned_account_and_rejects_wrong_native_sender(monkeypatch):
    monkeypatch.setattr(fixture, "ACCOUNT_ID", uuid4().int >> 80)
    store = get_runtime_store()
    with TestClient(app) as client:
        project, product = _saved_project(store, client)
        connection = store.get(CONNECTION, str(project))
        created = _ensure_customer_identity(project, product, connection)
        assert created.profile_config["rollout_scope"] == REVIEWED_SCOPE
        assert created.eligibility == reviewed_eligibility()
        assert _ensure_customer_identity(project, product, connection).id == created.id
        with pytest.raises(ValueError, match="uniquely match"):
            _ensure_customer_identity(project, product, {**connection, "telegram_user_id": 1803})


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_real_search_builds_ready_plan_on_first_pass_without_sending(monkeypatch, legacy):
    monkeypatch.setattr(fixture, "ACCOUNT_ID", uuid4().int >> 80)
    store = get_runtime_store()
    with TestClient(app) as client:
        project, product = _saved_project(store, client)
        if legacy:
            sender, _ = legacy_sender(store, project, product, fixture.ACCOUNT_ID)
            # Simulate an operator process which had previously read the narrow allowlist.
            assert distribution_control_plane_service.get_identity(UUID(sender)).eligibility == LEGACY_FORMATS
        group = _saved_group(store, project, product)
        group.metadata["recent_context"][0]["url"] = GROUP_URL + "/8"
        mapping = AudienceDistributionMapView(
            product_id=product.id, product_revision_id=product.revision_id,
            top_icp_count=1, opportunity_count=1, opportunities=[group],
        )
        store.put("audience_distribution_map", str(product.id), mapping.model_dump(mode="json"))
        monkeypatch.setattr(refresh.icp_service, "get", _icps)
        audience = SimpleNamespace(discover=AsyncMock(return_value=mapping))
        checked = AsyncMock(return_value=TelegramOpportunityPreflightResult(
            status="READY", handle="fixture_review_group", action_target_mode="STANDALONE_POST",
        ))
        service = refresh.AutonomousOpportunityRefreshService(
            store=store, audience_service=audience,
            telegram_preflight_service=SimpleNamespace(check_target=checked),
        )
        store.delete("autonomous_opportunity_refresh", str(product.id))
        before = growth_mandate_service.get(product.id)
        [result] = await service.run_once(product_id=product.id, force=True)
        assert result["status"] == "REFRESHED", result
        [play] = [p for p in distribution_play_service.get(product.id).plays
                  if p.action_type == "STANDALONE_POST"]
        assert play.status == "READY", play.blockers
        identity = distribution_control_plane_service.get_identity(play.selected_identity_id)
        assert identity.profile_config["telegram_user_id"] == fixture.ACCOUNT_ID
        assert identity.eligibility == reviewed_eligibility()
        if legacy:
            assert str(identity.id) == sender
        assert growth_mandate_service.get(product.id) == before
        for ns in ("customer_telegram_publish_receipt", "telegram_autonomous_join_attempts_v1"):
            assert not store.list_namespace(ns, match={"project_id": str(project)})


def test_owner_skip_survives_assignment_but_does_not_consume_other_messages():
    store = MemoryRuntimeStateStore()
    product, action, identity = uuid4(), str(uuid4()), uuid4()
    store.put("distribution_experiment", str(uuid4()), {"product_id": str(product), "action_id": action})
    store.put("distribution_action", action, {
        "platform": "TELEGRAM", "action_type": "REPLY", "status": "SKIPPED", "target_url": GROUP_URL + "/55",
        "operational_metadata": {
            "telegram_group_review_only": True, "telegram_target_entity_id": 991042,
            "customer_skipped_target": True,
        },
    })
    saved = telegram_target_key("REPLY", GROUP_URL + "/55", 991042)
    assert processed_telegram_target_keys(store, product, identity_id=identity) == {saved}
    assert processed_telegram_targets_by_identity(store, product) == {"*": {saved}}
    assert not processed_telegram_target_keys(store, uuid4(), identity_id=identity)
