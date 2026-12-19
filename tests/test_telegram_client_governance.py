from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.telegram_client_governance as governance
from app.action_drafting import DistributionActionDraftingService
from app.channel_execution import PublisherMode
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.distribution_types import DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_client_governance import (
    CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE,
    CUSTOMER_TELEGRAM_OBSERVATION_NAMESPACE,
    CustomerTelegramGovernanceService,
    TelegramAutomationAuthorizationRequest,
    TelegramAutomationStatus,
    TelegramRemoteMessageState,
    TelegramRemoteObservationResult,
)
from app.telegram_client_publishing import (
    CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
    CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE,
    CustomerTelegramClientPublishError,
    TelegramClientPublishOutcome,
    TelegramClientPublishReceipt,
    TelegramConnectionStatus,
    TelegramPublishCadenceError,
    TelegramPublishRequest,
)


class FakeCustomerFunnel:
    def __init__(self, project: dict) -> None:
        self.project = project

    def get_project_payload(self, project_id, customer_token: str) -> dict:
        assert customer_token == "customer-token"
        assert str(project_id) == str(self.project["project_id"])
        return dict(self.project)


class FakeDistributionExecution:
    def __init__(self, action, experiment) -> None:
        self.action = action
        self.experiment = experiment

    def get_action(self, action_id):
        assert action_id == self.action.id
        return self.action

    def get_experiment(self, experiment_id):
        assert experiment_id == self.experiment.id
        return self.experiment


class FakePublishService:
    def __init__(self, receipt: TelegramClientPublishReceipt | None) -> None:
        self.receipt = receipt
        self.connected = True
        self.blocker: str | None = None
        self.publish_calls: list[tuple] = []

    def readiness_blocker(self) -> str | None:
        return self.blocker

    def is_connected(self, project_id) -> bool:
        return self.connected

    def get_receipt(self, action_id):
        if self.receipt is None:
            return None
        return self.receipt if action_id == self.receipt.action_id else None

    async def publish(self, project_id, customer_token, action_id, payload):
        self.publish_calls.append((project_id, customer_token, action_id, payload.retry))
        assert self.receipt is not None
        return self.receipt

    async def publish_internal(self, project_id, project, action_id, payload):
        self.publish_calls.append((project_id, "internal", action_id, payload.retry))
        assert str(project.get("product_id")) != ""
        assert self.receipt is not None
        return self.receipt


class FakeSecretStore:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, reference: str) -> str | None:
        return self.values.get(reference)


class FakeObservationTransport:
    def __init__(self, results: list[TelegramRemoteObservationResult]) -> None:
        self.results = list(results)
        self.calls: list[dict] = []

    async def observe(self, *, session: str, target_username: str, message_id: int):
        self.calls.append(
            {
                "session": session,
                "target_username": target_username,
                "message_id": message_id,
            }
        )
        return self.results.pop(0)


def _settings():
    return SimpleNamespace(
        telegram_client_publish_provider="telethon",
        telegram_client_publish_public_ready=True,
        telegram_client_publish_api_id=12345,
        telegram_client_publish_api_hash=SecretStr("api-hash-secret"),
        provider_secret_encryption_key=SecretStr("configured-encryption-key"),
    )


def _fixture(monkeypatch):
    store = MemoryRuntimeStateStore()
    project_id = uuid4()
    product_id = uuid4()
    experiment_id = uuid4()
    action_id = uuid4()
    project = {
        "id": project_id,
        "project_id": project_id,
        "product_id": product_id,
        "telegram_review_policy": "AUTOMATIC",
        "channel_publisher_modes": {
            DistributionPlatform.TELEGRAM.value: PublisherMode.CLIENT_OWNED.value,
        },
    }
    action = SimpleNamespace(
        id=action_id,
        platform=DistributionPlatform.TELEGRAM,
        experiment_id=experiment_id,
    )
    experiment = SimpleNamespace(id=experiment_id, product_id=product_id)
    receipt = TelegramClientPublishReceipt(
        action_id=action_id,
        outcome=TelegramClientPublishOutcome.EXECUTED,
        message="confirmed",
        external_reference="telegram-client:123456:88",
        executed_url="https://t.me/relationship_group/88",
        published_at=datetime(2026, 9, 8, 18, 0, tzinfo=UTC),
        metadata={
            "target_username": "relationship_group",
            "remote_peer_id": 123456,
            "remote_message_id": 88,
        },
        created_at=datetime(2026, 9, 8, 18, 0, tzinfo=UTC),
    )
    publish_service = FakePublishService(receipt)
    monkeypatch.setattr(governance, "customer_funnel_service", FakeCustomerFunnel(project))
    monkeypatch.setattr(
        governance,
        "distribution_execution_service",
        FakeDistributionExecution(action, experiment),
    )
    monkeypatch.setattr(governance, "customer_telegram_client_publish_service", publish_service)
    store.put(
        CUSTOMER_PROJECT_NAMESPACE,
        str(project_id),
        {
            **project,
            "id": str(project_id),
            "product_id": str(product_id),
        },
    )
    store.put(
        CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
        str(project_id),
        {
            "project_id": str(project_id),
            "status": TelegramConnectionStatus.ACTIVE.value,
            "secret_reference": "SESSION_REF",
        },
    )
    return store, project, action, receipt, publish_service


def _service(store, results=None):
    return CustomerTelegramGovernanceService(
        store=store,
        settings=_settings(),
        secret_store=FakeSecretStore({"SESSION_REF": "secret-session"}),
        observation_transport=FakeObservationTransport(results or []),
    )


@pytest.mark.parametrize("status", ["ENABLED", "PAUSED", "REVOKED"])
def test_remove_join_scope_only_even_when_publishing_is_blocked(monkeypatch, status):
    store, project, _, _, publish = _fixture(monkeypatch)
    project_id = project["project_id"]
    service = _service(store)
    project["telegram_review_policy"] = "REQUIRE_APPROVAL"
    publish.blocker = "Cannot publish"
    key = CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project_id)
    assert service.disable_community_joins(project_id, "customer-token").status == "DISABLED"
    assert store.get(*key) is None
    record = {
        "status": status, "project_id": str(project_id), "max_publishes_per_day": 2,
        "authorized_at": "2026-11-10T12:00:00Z", "allow_community_joins": True,
    }
    store.put(*key, record)
    for _ in range(2):
        result = service.disable_community_joins(project_id, "customer-token")
        assert not result.readiness_ok and not result.allow_community_joins
        assert result.review_policy == "REQUIRE_APPROVAL"
        assert store.get(*key) == {**record, "allow_community_joins": False}


def test_remove_join_scope_never_restores_a_concurrently_revoked_grant(monkeypatch):
    store, project, *_ = _fixture(monkeypatch)
    key = CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project["project_id"])
    store.put(*key, {"status": "ENABLED", "allow_community_joins": True})
    swap = store.compare_and_swap

    def revoke_first(*args):
        store.put(*key, {"status": "REVOKED"})
        return swap(*args)

    monkeypatch.setattr(store, "compare_and_swap", revoke_first)
    with pytest.raises(CustomerTelegramClientPublishError, match="permissions changed"):
        _service(store).disable_community_joins(project["project_id"], "customer-token")
    assert store.get(*key) == {"status": "REVOKED"}


@pytest.mark.parametrize("revoke", [False, True])
def test_stopping_automation_cannot_restore_removed_join_permission(monkeypatch, revoke):
    store, project, *_ = _fixture(monkeypatch)
    service = _service(store)
    project_id = project["project_id"]
    key = CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project_id)
    store.put(*key, {"status": "ENABLED", "allow_community_joins": True, "max_publishes_per_day": 2})
    swap = store.compare_and_swap

    def disable_joins_first(*args):
        monkeypatch.setattr(store, "compare_and_swap", swap)
        service.disable_community_joins(project_id, "customer-token")
        return swap(*args)

    monkeypatch.setattr(store, "compare_and_swap", disable_joins_first)
    stop = service.revoke_automation if revoke else service.pause_automation
    result = stop(project_id, "customer-token")
    assert result.status == ("REVOKED" if revoke else "PAUSED")
    assert not result.allow_community_joins
    assert result.max_publishes_per_day == 2


def test_automation_requires_explicit_confirmation_and_live_readiness(monkeypatch) -> None:
    store, project, _, _, publish_service = _fixture(monkeypatch)
    service = _service(store)
    project_id = project["project_id"]

    with pytest.raises(CustomerTelegramClientPublishError, match="Explicit confirmation"):
        service.authorize_automation(
            project_id,
            "customer-token",
            TelegramAutomationAuthorizationRequest(
                confirm_client_owned_execution=False,
                max_publishes_per_day=2,
            ),
        )

    publish_service.blocker = "Telegram publishing paused"
    with pytest.raises(CustomerTelegramClientPublishError, match="paused"):
        service.authorize_automation(
            project_id,
            "customer-token",
            TelegramAutomationAuthorizationRequest(
                confirm_client_owned_execution=True,
                max_publishes_per_day=2,
            ),
        )

    publish_service.blocker = None
    authorized = service.authorize_automation(
        project_id,
        "customer-token",
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            max_publishes_per_day=2,
        ),
    )
    assert authorized.status == TelegramAutomationStatus.ENABLED
    assert authorized.max_publishes_per_day == 2
    assert authorized.allow_community_joins is False
    assert authorized.readiness_ok is True

    with_join_scope = service.authorize_automation(
        project_id,
        "customer-token",
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            allow_community_joins=True,
            max_publishes_per_day=2,
        ),
    )
    assert with_join_scope.allow_community_joins is True
    assert service.automation_status_internal(project_id).allow_community_joins is True

    # A new authorization without this scope revokes auto-join permission.
    rescoped = service.authorize_automation(
        project_id,
        "customer-token",
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            max_publishes_per_day=2,
        ),
    )
    assert rescoped.allow_community_joins is False


@pytest.mark.asyncio
async def test_automated_publish_rechecks_pause_revoke_and_daily_limit(monkeypatch) -> None:
    store, project, action, receipt, publish_service = _fixture(monkeypatch)
    service = _service(store)
    project_id = project["project_id"]

    with pytest.raises(CustomerTelegramClientPublishError, match="not explicitly enabled"):
        await service.automated_publish(
            project_id,
            "customer-token",
            action.id,
            TelegramPublishRequest(),
        )

    service.authorize_automation(
        project_id,
        "customer-token",
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            max_publishes_per_day=1,
        ),
    )
    service.pause_automation(project_id, "customer-token")
    with pytest.raises(CustomerTelegramClientPublishError, match="not explicitly enabled"):
        await service.automated_publish(
            project_id,
            "customer-token",
            action.id,
            TelegramPublishRequest(),
        )

    service.authorize_automation(
        project_id,
        "customer-token",
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            max_publishes_per_day=1,
        ),
    )
    publish_service.receipt = None
    store.put(
        CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE,
        str(project_id),
        {
            "project_id": str(project_id),
            "history": [
                {
                    "fingerprint": "existing",
                    "published_at": datetime.now(UTC).isoformat(),
                }
            ],
        },
    )
    with pytest.raises(CustomerTelegramClientPublishError, match="limited to 1"):
        await service.automated_publish(
            project_id,
            "customer-token",
            action.id,
            TelegramPublishRequest(),
        )

    publish_service.receipt = receipt
    store.clear_namespace(CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE)
    result = await service.automated_publish(
        project_id,
        "customer-token",
        action.id,
        TelegramPublishRequest(retry=True),
    )
    assert result == receipt
    assert len(publish_service.publish_calls) == 0

    service.revoke_automation(project_id, "customer-token")
    with pytest.raises(CustomerTelegramClientPublishError, match="not explicitly enabled"):
        await service.automated_publish(
            project_id,
            "customer-token",
            action.id,
            TelegramPublishRequest(),
        )


@pytest.mark.asyncio
async def test_internal_automation_publish_reuses_explicit_project_authorization(monkeypatch) -> None:
    store, project, action, receipt, publish_service = _fixture(monkeypatch)
    service = _service(store)
    project_id = project["project_id"]

    with pytest.raises(CustomerTelegramClientPublishError, match="not explicitly enabled"):
        await service.automated_publish_internal(
            project_id,
            action.id,
            TelegramPublishRequest(),
        )

    service.authorize_automation(
        project_id,
        "customer-token",
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            max_publishes_per_day=2,
        ),
    )

    result = await service.automated_publish_internal(
        project_id,
        action.id,
        TelegramPublishRequest(retry=True),
    )

    assert result == receipt
    assert service.automation_status_internal(project_id).status == TelegramAutomationStatus.ENABLED
    assert publish_service.publish_calls == []


@pytest.mark.asyncio
async def test_observation_records_present_then_removed_without_secret_leak(monkeypatch) -> None:
    store, project, action, _, _ = _fixture(monkeypatch)
    transport = FakeObservationTransport(
        [
            TelegramRemoteObservationResult(state=TelegramRemoteMessageState.PRESENT),
            TelegramRemoteObservationResult(
                state=TelegramRemoteMessageState.REMOVED,
                provider_code="MESSAGE_NOT_FOUND",
                restriction_signal="MESSAGE_REMOVED_OR_UNAVAILABLE",
            ),
        ]
    )
    service = CustomerTelegramGovernanceService(
        store=store,
        settings=_settings(),
        secret_store=FakeSecretStore({"SESSION_REF": "secret-session"}),
        observation_transport=transport,
    )
    project_id = project["project_id"]

    first = await service.observe_publish(project_id, "customer-token", action.id)
    second = await service.observe_publish(project_id, "customer-token", action.id)

    assert first.latest.state == TelegramRemoteMessageState.PRESENT
    assert second.latest.state == TelegramRemoteMessageState.REMOVED
    assert second.latest.restriction_signal == "MESSAGE_REMOVED_OR_UNAVAILABLE"
    assert len(second.history) == 2
    assert transport.calls[0]["session"] == "secret-session"
    assert "secret-session" not in second.model_dump_json()
    persisted = store.get(CUSTOMER_TELEGRAM_OBSERVATION_NAMESPACE, str(action.id))
    assert persisted is not None
    assert "secret-session" not in str(persisted)


@pytest.mark.asyncio
async def test_observation_refreshes_native_join_attribution_best_effort(monkeypatch) -> None:
    store, project, action, _, _ = _fixture(monkeypatch)
    service = _service(
        store,
        [TelegramRemoteObservationResult(state=TelegramRemoteMessageState.PRESENT)],
    )

    class FakeNativeAttribution:
        def __init__(self) -> None:
            self.calls = []

        async def sync_for_action_internal(self, project_id, action_id):
            self.calls.append((project_id, action_id))
            return SimpleNamespace(
                join_count=5,
                last_delta_joins=2,
                analytics_pending=False,
                last_synced_at=datetime(2026, 9, 27, 12, 0, tzinfo=UTC),
            )

    native = FakeNativeAttribution()
    monkeypatch.setattr(governance, "telegram_native_attribution_service", native)

    view = await service.observe_publish(
        project["project_id"],
        "customer-token",
        action.id,
    )

    assert native.calls == [(project["project_id"], action.id)]
    assert view.native_join_count == 5
    assert view.native_join_delta == 2
    assert view.native_attribution_pending is False
    assert view.native_attribution_synced_at == datetime(
        2026,
        9,
        27,
        12,
        0,
        tzinfo=UTC,
    )


@pytest.mark.asyncio
async def test_observation_records_restriction_and_denies_cross_project_access(monkeypatch) -> None:
    store, project, action, _, _ = _fixture(monkeypatch)
    transport = FakeObservationTransport(
        [
            TelegramRemoteObservationResult(
                state=TelegramRemoteMessageState.INACCESSIBLE,
                provider_code="COMMUNITY_NOT_ACCESSIBLE",
                restriction_signal="COMMUNITY_RESTRICTED",
            )
        ]
    )
    service = CustomerTelegramGovernanceService(
        store=store,
        settings=_settings(),
        secret_store=FakeSecretStore({"SESSION_REF": "secret-session"}),
        observation_transport=transport,
    )
    view = await service.observe_publish(project["project_id"], "customer-token", action.id)
    assert view.latest.state == TelegramRemoteMessageState.INACCESSIBLE
    assert view.latest.restriction_signal == "COMMUNITY_RESTRICTED"

    foreign = dict(project)
    foreign["product_id"] = uuid4()
    monkeypatch.setattr(governance, "customer_funnel_service", FakeCustomerFunnel(foreign))
    with pytest.raises(CustomerTelegramClientPublishError, match="does not belong"):
        service.get_observation(project["project_id"], "customer-token", action.id)


def test_reset_clears_governance_state(monkeypatch) -> None:
    store, project, action, _, _ = _fixture(monkeypatch)
    service = _service(store)
    store.put(
        CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE,
        str(project["project_id"]),
        {"status": TelegramAutomationStatus.ENABLED.value},
    )
    store.put(
        CUSTOMER_TELEGRAM_OBSERVATION_NAMESPACE,
        str(action.id),
        {"action_id": str(action.id)},
    )
    service.reset()
    assert store.list_namespace(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE) == []
    assert store.list_namespace(CUSTOMER_TELEGRAM_OBSERVATION_NAMESPACE) == []


def test_internal_automation_authorization_and_pause_reuse_live_gates(monkeypatch) -> None:
    store, project, _, _, publish_service = _fixture(monkeypatch)
    service = _service(store)
    project_id = project["project_id"]

    publish_service.blocker = "Telegram publishing paused"
    with pytest.raises(CustomerTelegramClientPublishError, match="paused"):
        service.authorize_automation_internal(
            project_id,
            TelegramAutomationAuthorizationRequest(
                confirm_client_owned_execution=True,
                max_publishes_per_day=1,
            ),
        )

    publish_service.blocker = None
    authorized = service.authorize_automation_internal(
        project_id,
        TelegramAutomationAuthorizationRequest(
            confirm_client_owned_execution=True,
            max_publishes_per_day=1,
        ),
    )
    assert authorized.status == TelegramAutomationStatus.ENABLED
    assert authorized.max_publishes_per_day == 1

    paused = service.pause_automation_internal(project_id)
    assert paused.status == TelegramAutomationStatus.PAUSED


@pytest.mark.asyncio
@pytest.mark.parametrize("internal", [False, True])
async def test_legacy_grant_or_resuming_automation_does_not_bypass_exact_manual_review(monkeypatch, internal):
    store, project, action, _, publish_service = _fixture(monkeypatch)
    project.pop("telegram_review_policy")
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project["project_id"]), project)
    action.status = "APPROVED"  # The old worker can have produced this status itself.
    publish_service.receipt = None
    service = _service(store)
    project_id = project["project_id"]
    grant = TelegramAutomationAuthorizationRequest(confirm_client_owned_execution=True)
    enabled = service.authorize_automation(project_id, "customer-token", grant)
    assert enabled.status == TelegramAutomationStatus.ENABLED
    assert enabled.review_policy == "REQUIRE_APPROVAL"
    service.pause_automation(project_id, "customer-token")
    resumed = service.authorize_automation(project_id, "customer-token", grant)
    assert resumed.review_policy == "REQUIRE_APPROVAL"
    with pytest.raises(CustomerTelegramClientPublishError, match="Manual approval"):
        if internal:
            await service.automated_publish_internal(project_id, action.id, TelegramPublishRequest())
        else:
            await service.automated_publish(project_id, "customer-token", action.id, TelegramPublishRequest())
    assert publish_service.publish_calls == []

@pytest.mark.parametrize("kind", ["COMMENT", "REPLY", "STANDALONE_POST"])
async def test_project_quota_blocks_automatic_writer_only_within_the_rolling_window(monkeypatch, kind):
    product, project = SimpleNamespace(id=uuid4()), uuid4()
    store = MemoryRuntimeStateStore()
    gate = SimpleNamespace(store=store, project_id=lambda _: project, require_target=AsyncMock())
    writer = DistributionActionDraftingService(publisher_access_gate=gate)
    compose = AsyncMock(return_value=("target", "draft"))
    monkeypatch.setattr(writer, "_compose_single", compose)
    monkeypatch.setattr(
        "app.action_drafting.distribution_execution_service.require_active_slot", lambda *_: None,
    )
    monkeypatch.setattr(governance, "customer_telegram_governance_service", _service(store))
    opportunity = SimpleNamespace(metadata={"action_target_url": "https://t.me/another/100"})
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity", lambda _: opportunity,
    )
    play = SimpleNamespace(status="READY", platform="TELEGRAM", action_type=kind, opportunity_id=uuid4())
    store.put(
        CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project),
        {"status": "ENABLED", "max_publishes_per_day": 1},
    )
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), {"telegram_review_policy": "AUTOMATIC"})

    def last_published(hours):
        store.put(CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE, str(project), {
            "history": [{"published_at": (datetime.now(UTC) - timedelta(hours=hours)).isoformat()}],
        })

    last_published(2)
    with pytest.raises(TelegramPublishCadenceError, match="limited to 1"):
        await writer._draft_single(product=product, play=play, check_automatic_cadence=True)
    gate.require_target.assert_not_awaited()
    compose.assert_not_awaited()
    last_published(25)
    await writer._draft_single(product=product, play=play, check_automatic_cadence=True)
    compose.assert_awaited_once()
    last_published(2)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), {"telegram_review_policy": "REQUIRE_APPROVAL"})
    await writer._draft_single(product=product, play=play, check_automatic_cadence=True)
    assert compose.await_count == 2
