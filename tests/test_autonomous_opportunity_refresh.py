from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.autonomous_opportunity_refresh import (
    AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
    AutonomousOpportunityRefreshService,
)
from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.manual_opportunity_refresh import ManualOpportunityRefreshService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_membership_recovery import TelegramAutonomousJoinBlocked
from app.telegram_client_governance import CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE
from app.telegram_client_publishing import CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory


class FakeAudienceService:
    def __init__(self) -> None:
        self.calls = 0

    async def discover(self, product, icps):
        del product, icps
        self.calls += 1
        return SimpleNamespace(opportunity_count=3)


def _mandate(*, status: GrowthMandateStatus = GrowthMandateStatus.ACTIVE) -> GrowthMandateView:
    now = datetime.now(UTC)
    return GrowthMandateView(
        id=uuid4(),
        product_id=uuid4(),
        version=1,
        status=status,
        total_budget_cap=100,
        target_max_cac=10,
        max_autonomous_spend_per_experiment=0,
        max_autonomous_spend_per_day=0,
        max_concurrent_running_experiments=1,
        allowed_platforms=[DistributionPlatform.TELEGRAM],
        allowed_actions=[DistributionActionType.COMMENT],
        autonomous_prepare=True,
        autonomous_approve=True,
        autonomous_paid_activation=False,
        approval_threshold=0,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_refresh_discovers_and_rebuilds_plays_only_when_due(monkeypatch) -> None:
    store = MemoryRuntimeStateStore()
    mandate = _mandate()
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(mandate.product_id),
        mandate.model_dump(mode="json"),
    )
    audience = FakeAudienceService()
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)

    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.product_intake_service.get_product",
        lambda product_id: SimpleNamespace(id=product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.icp_service.get",
        lambda product_id: SimpleNamespace(product_id=product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_control_plane_service.list_identities",
        lambda: [],
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_control_plane_service.list_policies",
        lambda: [],
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_control_plane_service.list_campaign_slots",
        lambda: [],
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.generate",
        lambda *args, **kwargs: SimpleNamespace(play_count=5, ready_count=2),
    )

    first = await service.run_once(interval_seconds=21600)
    second = await service.run_once(interval_seconds=21600)

    assert first[0]["status"] == "REFRESHED"
    assert first[0]["opportunity_count"] == 3
    assert first[0]["play_count"] == 5
    assert first[0]["ready_play_count"] == 2
    assert second[0]["status"] == "NOT_DUE"
    assert audience.calls == 1
    marker = store.get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(mandate.product_id))
    assert marker is not None
    assert marker["status"] == "REFRESHED"
    assert marker["last_success_at"]


@pytest.mark.parametrize(("options", "authorized", "expected_group_calls"), [
    ({}, True, 0),
    ({"prepare_group_memberships": True}, False, 0),
    ({"prepare_group_memberships": True}, True, 2),
    ({"prepare_group_memberships": True, "force": True}, True, 0),
])
@pytest.mark.asyncio
async def test_due_refresh_prepares_only_opted_in_confirmed_known_groups_before_discovery(
    monkeypatch, options, authorized, expected_group_calls,
) -> None:
    store = MemoryRuntimeStateStore()
    mandate = _mandate().model_copy(
        update={"allowed_actions": [DistributionActionType.STANDALONE_POST]},
    )
    product_id = mandate.product_id
    project_id = uuid4()
    store.put(GROWTH_MANDATE_NAMESPACE, str(product_id), mandate.model_dump(mode="json"))
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), {
        "id": str(project_id),
        "product_id": str(product_id),
        "telegram_review_policy": "REQUIRE_APPROVAL",
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project_id), {
        "status": "ENABLED",
        "allow_community_joins": authorized,
    })
    store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id), {
        "status": "ACTIVE",
        "telegram_user_id": 12345,
    })
    registry = TelegramCommunityRegistry(store)
    restrictions = TelegramCommunityRestrictionMemory(store)
    for entity_id, (handle, decision, native_status, kind, access) in enumerate([
        ("confirmedgroup", "CONFIRMED", "VERIFIED", "GROUP", "JOIN_REQUIRED"),
        ("blockedjoin", "CONFIRMED", "VERIFIED", "GROUP", "JOIN_REQUIRED"),
        ("unconfirmedaudience", "UNKNOWN", "VERIFIED", "GROUP", "JOIN_REQUIRED"),
        ("unverifiednative", "CONFIRMED", "UNVERIFIED", "GROUP", "JOIN_REQUIRED"),
        ("channelpeer", "CONFIRMED", "VERIFIED", "CHANNEL", "JOIN_REQUIRED"),
        ("alreadyready", "CONFIRMED", "VERIFIED", "GROUP", "READY"),
        ("legacygroup", "CONFIRMED", "VERIFIED", "GROUP", "JOIN_REQUIRED"),
        ("tinygroup", "CONFIRMED", "VERIFIED", "GROUP", "JOIN_REQUIRED"),
    ], start=100):
        registry.upsert(
            product_id=product_id,
            canonical_key=f"telegram:{entity_id}:community",
            title=handle, url=f"https://t.me/{handle}", kind=kind,
            metadata={
                "handle": handle,
                "telegram_entity_id": entity_id,
                "audience_decision": decision,
                "community_fit_pass": decision == "CONFIRMED",
                "native_research_status": native_status,
                "group_evidence_version": None if handle == "legacygroup" else 1,
                "surface_kind": kind, "member_count": 5 if handle == "tinygroup" else 60,
                "source_checked_at": datetime.now(UTC).isoformat(),
                "recent_context": [{
                    "message_id": 24, "published_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                    "text": "We can help you find the right community for your project",
                }],
            },
        )
        restrictions.observe_preflight(
            project_id, SimpleNamespace(status=access, handle=handle),
            account_key=restrictions.account_key(project_id),
        )

    calls = []

    class Membership:
        async def prepare_group_for_review(self, **payload):
            assert payload["project_id"] == project_id
            assert payload["product_id"] == product_id
            calls.append(payload["target_url"])
            if payload["target_url"].endswith("/blockedjoin"):
                raise TelegramAutonomousJoinBlocked("PRIVATE_PROVIDER_ERROR")
            return "JOINED_AND_READY"

    class Audience(FakeAudienceService):
        async def discover(self, product, icps):
            calls.append("DISCOVER")
            return await super().discover(product, icps)

    service = AutonomousOpportunityRefreshService(
        store=store, audience_service=Audience(), telegram_membership_service=Membership(),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.product_intake_service.get_product",
        lambda product_id: SimpleNamespace(id=product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.icp_service.get", lambda product_id: [],
    )
    for method in ("list_identities", "list_policies", "list_campaign_slots"):
        monkeypatch.setattr(
            f"app.autonomous_opportunity_refresh.distribution_control_plane_service.{method}",
            lambda: [],
        )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.generate",
        lambda *args, **kwargs: SimpleNamespace(play_count=1, ready_count=1),
    )

    result, = await service.run_once(**options)
    assert result["status"] == "REFRESHED"
    assert calls[-1] == "DISCOVER"
    assert len(calls[:-1]) == expected_group_calls
    if expected_group_calls:
        assert set(calls[:-1]) == {"https://t.me/confirmedgroup", "https://t.me/blockedjoin"}
        assert result["telegram_group_membership"] == {
            "attempted": 2, "joined_and_ready": 1, "already_ready": 0, "blocked": 1,
        }
        assert "PRIVATE_PROVIDER_ERROR" not in str(result)
        assert "https://t.me/" not in str(result)
    else:
        assert "telegram_group_membership" not in result

    not_due, = await service.run_once(
        prepare_group_memberships=options.get("prepare_group_memberships", False),
    )
    assert not_due["status"] == "NOT_DUE"
    assert len(calls) == expected_group_calls + 1


@pytest.mark.asyncio
async def test_refresh_ignores_paused_and_non_telegram_mandates() -> None:
    store = MemoryRuntimeStateStore()
    paused = _mandate(status=GrowthMandateStatus.PAUSED)
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(paused.product_id),
        paused.model_dump(mode="json"),
    )
    now = datetime.now(UTC)
    non_telegram = paused.model_copy(
        update={
            "id": uuid4(),
            "product_id": uuid4(),
            "status": GrowthMandateStatus.ACTIVE,
            "allowed_platforms": [DistributionPlatform.INSTAGRAM],
            "allowed_actions": [DistributionActionType.PAID_CAMPAIGN],
            "created_at": now,
            "updated_at": now,
        }
    )
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(non_telegram.product_id),
        non_telegram.model_dump(mode="json"),
    )
    audience = FakeAudienceService()
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)

    result = await service.run_once(interval_seconds=21600)

    assert result == []
    assert audience.calls == 0


@pytest.mark.asyncio
async def test_failed_refresh_preserves_retryability_and_safe_diagnostic(monkeypatch) -> None:
    store = MemoryRuntimeStateStore()
    mandate = _mandate()
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(mandate.product_id),
        mandate.model_dump(mode="json"),
    )

    class FailingAudienceService:
        async def discover(self, product, icps):
            del product, icps
            raise RuntimeError("provider detail that should not be persisted")

    service = AutonomousOpportunityRefreshService(
        store=store,
        audience_service=FailingAudienceService(),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.product_intake_service.get_product",
        lambda product_id: SimpleNamespace(id=product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.icp_service.get",
        lambda product_id: SimpleNamespace(product_id=product_id),
    )

    first = await service.run_once(interval_seconds=21600)
    second = await service.run_once(interval_seconds=21600)

    assert first[0]["status"] == "FAILED"
    assert first[0]["error_type"] == "RuntimeError"
    assert "provider detail" not in str(first[0])
    assert second[0]["status"] == "NOT_DUE"
    assert second[0]["reason"] == "PERSISTENT_RETRY_BACKOFF"
    assert second[0]["next_attempt_at"] == first[0]["next_attempt_at"]
    assert first[0]["last_success_at"] is None
    assert first[0]["consecutive_failures"] == 1
    assert first[0]["retry_delay_seconds"] == 900


@pytest.mark.parametrize("force_legacy_cadence", [False, True])
@pytest.mark.asyncio
async def test_failed_refresh_resumes_after_due_and_backoff_grows(monkeypatch, force_legacy_cadence) -> None:
    store, mandate = MemoryRuntimeStateStore(), _mandate()
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(mandate.product_id),
        mandate.model_dump(mode="json"),
    )
    now = datetime.now(UTC)
    last_completed = {
        "attempted_at": (now - timedelta(hours=2)).isoformat(),
        "last_success_at": (now - timedelta(hours=1)).isoformat(),
        "telegram_preflight_checked": 2,
        "telegram_preflight_ready": 1,
        "telegram_preflight_join_required": 0,
        "telegram_preflight_excluded": 1,
    }
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(mandate.product_id), {
        "status": "REFRESHED", **last_completed,
        "next_attempt_at": None if force_legacy_cadence else (now - timedelta(minutes=5)).isoformat(),
        "unexpected_detail": "private older diagnostic",
    })

    class CountingFailures:
        calls = 0

        async def discover(self, product, icps):
            self.calls += 1
            raise RuntimeError("private provider detail")

    audience = CountingFailures()
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.product_intake_service.get_product",
        lambda product_id: SimpleNamespace(id=product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.icp_service.get",
        lambda product_id: SimpleNamespace(product_id=product_id),
    )
    if force_legacy_cadence:
        assert (await service.run_once(product_id=mandate.product_id))[0]["status"] == "NOT_DUE"
        manual = ManualOpportunityRefreshService(store=store, refresh_service=service)
        initial = await manual.run_once(product_id=mandate.product_id, force=True)
        assert (await manual.run_once(product_id=mandate.product_id, force=True))[0]["reason"] == (
            "PERSISTENT_RETRY_BACKOFF"
        )
    else:
        initial = await service.run_once(product_id=mandate.product_id)
    assert initial[0]["status"] == "FAILED"
    assert audience.calls == 1
    assert initial[0]["retry_delay_seconds"] == 900
    assert initial[0]["last_completed_search"] == last_completed

    # A completely new service instance gets the same persisted schedule.
    restarted = AutonomousOpportunityRefreshService(store=store, audience_service=audience)
    assert (await restarted.run_once(product_id=mandate.product_id))[0]["status"] == "NOT_DUE"
    assert audience.calls == 1

    record = store.get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(mandate.product_id))
    record["next_attempt_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(mandate.product_id), record)
    second = await restarted.run_once(product_id=mandate.product_id)
    assert second[0]["status"] == "FAILED"
    assert second[0]["consecutive_failures"] == 2
    assert second[0]["retry_delay_seconds"] == 1800
    assert second[0]["last_completed_search"] == last_completed
    assert audience.calls == 2
    assert "private provider detail" not in str(second)


def test_retry_policy_clamps_and_respects_existing_success_cadence() -> None:
    refresh = AutonomousOpportunityRefreshService(store=MemoryRuntimeStateStore())
    assert [refresh._failure_retry_delay(n) for n in (1, 2, 3, 4, 5, 6, 7, 40)] == [
        900, 1800, 3600, 7200, 14400, 21600, 21600, 21600
    ]
    clock = datetime(2026, 10, 18, 12, tzinfo=UTC)
    previous = {
        "status": "FAILED",
        "next_attempt_at": (clock + timedelta(minutes=30)).isoformat(),
    }
    assert not refresh._due(previous, now=clock, interval_seconds=21600)
    assert not refresh._due(previous, now=clock, interval_seconds=21600, force=True)
    assert refresh._due(previous, now=clock + timedelta(minutes=30), interval_seconds=21600)
    older = {"status": "REFRESHED", "last_success_at": clock.isoformat()}
    assert not refresh._due(older, now=clock + timedelta(hours=5), interval_seconds=21600)
    assert refresh._due(older, now=clock + timedelta(hours=6), interval_seconds=21600)
