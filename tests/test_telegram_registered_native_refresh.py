from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_telegram_adapter import (
    CommunityFirstTelegramDiscoveryAdapter,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_membership_recovery import AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
from app.telegram_publisher_access import TelegramPublisherAccessGate
from app.telegram_research import (
    SurfaceAvailability,
    TelegramCommunitySnapshot,
    TelegramFloodWaitError,
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramResearchConnector,
    TelegramSurfaceKind,
)


def _product():
    return SimpleNamespace(id=uuid4(), market="US", language="English")


def _icp():
    return SimpleNamespace(
        title="Founders",
        pain="Want to meet peers",
        trigger="Looking for other founders",
        alternatives=[],
    )


def _stored(store, product_id, handle, entity_id, *, invite=False):
    store.put(
        TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
        f"{product_id}:entity:{entity_id}",
        {
            "id": f"{product_id}:entity:{entity_id}",
            "product_id": str(product_id),
            "canonical_key": f"telegram:{entity_id}:community",
            "title": f"Founders {handle}",
            "url": f"https://t.me/{handle}",
            "kind": "GROUP",
            "audience_fit": {
                "confirmed": True,
                "reason": "NATIVE_COMMUNITY_OVERLAP",
                "terms": ["founders"],
            },
            "native_snapshot": {
                "handle": handle,
                "telegram_entity_id": entity_id,
                "native_research_status": "VERIFIED",
                "source_checked_at": "2026-01-01T00:00:00+00:00",
                "action_target_url": f"https://t.me/{handle}/10",
                "surface_kind": "GROUP",
            },
            "metadata": {
                "handle": handle,
                "telegram_entity_id": entity_id,
                "community_fit_pass": True,
                "community_fit_terms": ["founders"],
                "access_state": "JOIN_REQUIRED" if invite else "PUBLIC",
            },
        },
    )


def _snapshot(handle, entity_id):
    return TelegramCommunitySnapshot(
        entity_id=entity_id,
        username=handle,
        title=f"Founders {handle}",
        kind=TelegramSurfaceKind.GROUP,
        url=f"https://t.me/{handle}",
        about="Community for founders",
        source_checked_at=datetime(2026, 10, 18, tzinfo=UTC),
        reply_surface=SurfaceAvailability.AVAILABLE,
        standalone_post_surface=SurfaceAvailability.AVAILABLE,
    )


class FakeKnownPeerConnector:
    def __init__(self, *, failed_handle=None):
        self.calls = []
        self.failed_handle = failed_handle

    async def inspect_known(self, handles):
        self.calls.append(tuple(handles))
        return [
            TelegramKnownCommunityInspection(
                handle,
                "RETRYABLE_FAILED" if handle == self.failed_handle else "VERIFIED",
                None if handle == self.failed_handle else _snapshot(handle, 100 + int(handle[-1])),
            )
            for handle in handles
        ]

    async def discover(self, **kwargs):
        raise AssertionError("known-peer refresh must not issue contacts.Search")


@pytest.mark.asyncio
async def test_registry_rotates_seven_peers_without_research_search_calls():
    store = MemoryRuntimeStateStore()
    product = _product()
    for i in range(7):
        _stored(store, product.id, f"founders{i}", 100 + i)
    native = FakeKnownPeerConnector(failed_handle="founders3")
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native, store=store
    )
    observed = []
    for _ in range(3):
        current = await adapter.refresh_registered(product, [_icp()])
        assert len(current) == 7
        observed.extend(native.calls[-1])
        states = {item.metadata["handle"]: item.metadata for item in current}
        for handle in native.calls[-1]:
            assert states[handle]["registry_refresh_attempted"] is True
            assert states[handle]["registry_refresh_status"] in {
                "VERIFIED", "RETRYABLE_FAILED"
            }
        for handle in set(states) - set(native.calls[-1]):
            assert states[handle]["registry_refresh_status"] == "DEFERRED"
            assert states[handle]["source_checked_at"] in {
                "2026-01-01T00:00:00+00:00",
                "2026-10-18T00:00:00+00:00",
            }

    assert native.calls == [
        ("founders0", "founders1", "founders2"),
        ("founders3", "founders4", "founders5"),
        ("founders6",),
    ]
    assert sorted(set(observed)) == [f"founders{i}" for i in range(7)]
    cursor = store.get("telegram_registered_native_refresh_cursor", str(product.id))
    assert cursor["rotation"] == []
    assert len(store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)) == 7
    # A failed direct lookup must not erase previously verified native state.
    failed = next(
        row
        for row in store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
        if row["native_snapshot"]["handle"] == "founders3"
    )
    assert failed["native_snapshot"]["source_checked_at"] == (
        "2026-01-01T00:00:00+00:00"
    )


def _joined_refresh_fixture():
    now = datetime(2026, 11, 30, 14, tzinfo=UTC)
    store = MemoryRuntimeStateStore()
    product, project = _product(), uuid4()
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product.id),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {
        "status": "ACTIVE", "telegram_user_id": 42,
    })
    for i in range(7):
        _stored(store, product.id, f"founders{i}", 100 + i, invite=i == 6)
    row_key = f"{product.id}:entity:106"
    joined_row = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row_key)
    joined_row["native_snapshot"]["source_checked_at"] = (now - timedelta(hours=1)).isoformat()
    joined_row["metadata"]["publisher_target_eligible"] = False
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row_key, joined_row)

    class Preflight:
        async def check_community(self, *_args):
            return SimpleNamespace(status="READY", public_dict=lambda: {"status": "READY"})

    class Native(FakeKnownPeerConnector):
        async def inspect_known(self, handles):
            results = await super().inspect_known(handles)
            return [
                replace(item, snapshot=replace(item.snapshot, source_checked_at=now))
                for item in results
            ]

    gate = TelegramPublisherAccessGate(store, Preflight())
    native = Native()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native, store=store, publisher_access_gate=gate,
    )
    record = {
        "status": "JOINED_AND_READY", "product_id": str(product.id), "target_id": 106,
        "publisher_account_key": gate.restrictions.account_key(project), "handle": "founders6",
        "ready_at": (now - timedelta(minutes=1)).isoformat(),
    }
    return store, product, project, now, native, adapter, record


@pytest.mark.asyncio
@pytest.mark.parametrize(("offset", "first", "second"), [
    (0, ("founders6", "founders0", "founders1"), ("founders2", "founders3", "founders4")),
    (4, ("founders6", "founders4", "founders5"), ("founders0", "founders1", "founders2")),
])
async def test_joined_group_keeps_normal_refresh_rotation(offset, first, second):
    store, product, project, now, native, adapter, record = _joined_refresh_fixture()
    store.put(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, f"{project}:106", record)
    store.put("telegram_registered_native_refresh_cursor", str(product.id), {"next_index": offset})

    candidates = await adapter.refresh_registered(product, [_icp()], now=now)
    joined = next(candidate for candidate in candidates if candidate.metadata.get("handle") == "founders6")
    assert native.calls == [first]
    assert joined.metadata["registry_refresh_status"] == "VERIFIED"
    assert joined.metadata["access_state"] == "PUBLIC"
    assert joined.metadata["publisher_target_eligible"] is True
    assert joined.metadata["action_target_url"] == "https://t.me/founders6"
    assert joined.metadata["action_target_mode"] == "STANDALONE_POST"

    await adapter.refresh_registered(product, [_icp()], now=now)
    assert native.calls[-1] == second
    assert store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS) == [record]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["other_account", "other_entity", "expired", "failed"])
async def test_priority_ignores_unrelated_expired_or_unsuccessful_membership(invalid):
    store, product, project, now, native, adapter, record = _joined_refresh_fixture()
    if invalid == "other_account":
        record["publisher_account_key"] = "different-account"
    elif invalid == "other_entity":
        record["target_id"] = 107
    elif invalid == "expired":
        record["ready_at"] = (now - timedelta(days=2)).isoformat()
    else:
        record["status"] = "JOIN_ATTEMPTED"
    store.put(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, f"{project}:106", record)

    candidates = await adapter.refresh_registered(product, [_icp()], now=now)
    joined = next(candidate for candidate in candidates if candidate.metadata.get("handle") == "founders6")
    assert joined.metadata["registry_refresh_status"] == "DEFERRED"
    assert native.calls == [("founders0", "founders1", "founders2")]


@pytest.mark.asyncio
async def test_no_native_connector_retains_historical_snapshot_without_fake_refresh():
    store = MemoryRuntimeStateStore()
    product = _product()
    _stored(store, product.id, "founders0", 100)
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        store=store, use_default_research_connector=False
    )
    result = await adapter.refresh_registered(product, [_icp()])
    assert len(result) == 1
    assert result[0].metadata["native_research_status"] == "VERIFIED"
    assert result[0].metadata["registry_refresh_status"] == "INSPECTION_UNAVAILABLE"
    assert result[0].metadata["source_checked_at"] == "2026-01-01T00:00:00+00:00"
    assert store.get(
        "telegram_registered_native_refresh_cursor", str(product.id)
    ) is None


@pytest.mark.asyncio
async def test_reassigned_public_handle_does_not_inherit_the_previous_peers_audience(monkeypatch):
    store, product = MemoryRuntimeStateStore(), _product()
    _stored(store, product.id, "founders0", 999)
    native = FakeKnownPeerConnector()  # The same public handle now resolves to entity 100.
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=native, store=store)
    async def evaluate(**kwargs):
        assert kwargs["metadata"]["previous_telegram_entity_id"] == 999
        assert kwargs["metadata"]["telegram_entity_id"] == 100
        return {"status": "DISABLED"}
    monkeypatch.setattr(adapter._semantic_fit, "evaluate", evaluate)
    found, = await adapter.refresh_registered(product, [_icp()])
    assert found.metadata["audience_decision"] == "UNKNOWN" and found.metadata["action_target_url"] is None
    row, = adapter._registry.list_for_product(product.id)
    assert row["native_snapshot"]["telegram_entity_id"] == 100
    assert adapter._registry.hydrate_metadata(row)["audience_decision"] == "UNKNOWN"
    assert store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, f"{product.id}:entity:999")


@pytest.mark.asyncio
async def test_unverified_invitation_is_not_read_as_public_peer():
    store = MemoryRuntimeStateStore()
    product = _product()
    _stored(store, product.id, "founders0", 100, invite=True)
    native = FakeKnownPeerConnector()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native, store=store
    )
    result = await adapter.refresh_registered(product, [_icp()])
    assert len(result) == 1
    assert result[0].metadata["registry_refresh_status"] == "DEFERRED"
    assert native.calls == []


class FirstBatchFailsConnector(FakeKnownPeerConnector):
    async def inspect_known(self, handles):
        self.calls.append(tuple(handles))
        if len(self.calls) == 1:
            raise RuntimeError("temporary native lookup failure")
        return [
            TelegramKnownCommunityInspection(
                handle,
                "VERIFIED",
                _snapshot(handle, 100 + int(handle[-1])),
            )
            for handle in handles
        ]


@pytest.mark.asyncio
async def test_join_research_verifies_a_link_without_granting_write_access(monkeypatch):
    from app.telegram_community_registry import TelegramCommunityRegistry
    from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult

    store = MemoryRuntimeStateStore()
    product, project = _product(), uuid4()
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product.id), "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 123})
    store.put("customer_telegram_automation_authorization", str(project), {
        "status": "ENABLED", "allow_community_joins": True,
    })
    registry = TelegramCommunityRegistry(store)
    assert registry.stage_public_handle_if_new(
        product_id=product.id, handle="founders0", title="founders0", kind="UNKNOWN", metadata={},
    )
    class Preflight:
        async def check_community(self, _project, handle):
            return TelegramOpportunityPreflightResult(
                status="JOIN_REQUIRED", handle=handle, reason="USER_NOT_PARTICIPANT",
            )

    async def evaluate(**kwargs):
        assert kwargs["metadata"]["telegram_entity_id"] == 100
        return {"status": "EVALUATED", "direct_fit": True, "confidence": 0.96, "verdict": "DIRECT",
                "evidence": ["Community for founders"]}

    native = FakeKnownPeerConnector()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native, store=store,
        publisher_access_gate=TelegramPublisherAccessGate(store, Preflight()),
    )
    monkeypatch.setattr(adapter._semantic_fit, "evaluate", evaluate)
    found, = await adapter.refresh_registered(product, [_icp()])
    assert native.calls == [("founders0",)]
    assert found.kind == "GROUP" and found.metadata["audience_decision"] == "CONFIRMED"
    assert found.metadata["publisher_target_eligible"] is False
    assert found.metadata["action_target_url"] is None
    # Keep the native snapshot fresh while awaiting a join, without reassessing this audience.
    async def no_semantic(**_kwargs):
        raise AssertionError("already qualified")
    monkeypatch.setattr(adapter._semantic_fit, "evaluate", no_semantic)
    saved, = await adapter.refresh_registered(product, [_icp()])
    assert saved.metadata["registry_refresh_status"] == "VERIFIED"
    assert saved.metadata["publisher_target_eligible"] is False


@pytest.mark.asyncio
async def test_inspector_wide_failure_does_not_starve_remaining_registry_handles():
    store = MemoryRuntimeStateStore()
    product = _product()
    for i in range(6):
        _stored(store, product.id, f"founders{i}", 100 + i)
    native = FirstBatchFailsConnector()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native, store=store
    )

    first = await adapter.refresh_registered(product, [_icp()])
    states = {row.metadata["handle"]: row.metadata for row in first}
    for i in range(3):
        item = states[f"founders{i}"]
        assert item["registry_refresh_attempted"] is True
        assert item["registry_refresh_status"] == "RETRYABLE_FAILED"
        assert item["registry_refresh_error_type"] == "RuntimeError"
        assert item["source_checked_at"] == "2026-01-01T00:00:00+00:00"
    for i in range(3, 6):
        assert states[f"founders{i}"]["registry_refresh_status"] == "DEFERRED"

    cursor = store.get("telegram_registered_native_refresh_cursor", str(product.id))
    assert cursor["rotation"] == ["founders3", "founders4", "founders5"]
    assert cursor["last_batch_error_type"] == "RuntimeError"
    assert set(cursor["last_batch_statuses"].values()) == {"RETRYABLE_FAILED"}

    second = await adapter.refresh_registered(product, [_icp()])
    states = {row.metadata["handle"]: row.metadata for row in second}
    assert native.calls == [
        ("founders0", "founders1", "founders2"),
        ("founders3", "founders4", "founders5"),
    ]
    for i in range(3, 6):
        assert states[f"founders{i}"]["registry_refresh_status"] == "VERIFIED"
    cursor = store.get("telegram_registered_native_refresh_cursor", str(product.id))
    assert cursor["rotation"] == []
    assert cursor["last_batch_error_type"] is None

    # The failed first batch is retryable on the next rotation, not deleted.
    third = await adapter.refresh_registered(product, [_icp()])
    states = {row.metadata["handle"]: row.metadata for row in third}
    assert native.calls[-1] == ("founders0", "founders1", "founders2")
    assert states["founders0"]["registry_refresh_status"] == "VERIFIED"


class FakeReadOnlyTransport:
    def __init__(self):
        self.calls = []

    async def inspect_known(self, handles, *, recent_message_limit):
        self.calls.append(("inspect_known", tuple(handles), recent_message_limit))
        return [TelegramKnownCommunityInspection(h, "RETRYABLE_FAILED") for h in handles]

    async def discover_public(self, *args, **kwargs):
        raise AssertionError("refresh must never invoke new Telegram search")


@pytest.mark.asyncio
async def test_connector_inspection_caps_peer_count_and_does_not_search():
    transport = FakeReadOnlyTransport()
    connector = TelegramResearchConnector(transport, known_handle_limit=3)
    results = await connector.inspect_known(
        ["@Founders0", "founders0", "founders1", "founders2", "founders3"]
    )
    assert [row.handle for row in results] == [
        "founders0", "founders1", "founders2"
    ]
    assert transport.calls == [
        ("inspect_known", ("founders0", "founders1", "founders2"), 4)
    ]


class MixedBatchTransport:
    """No API or Telegram account; inspect_known logs the exact message limit."""

    def __init__(self, *, failure_limit=None, flood_on_limit=None):
        self.calls = []
        self.failure_limit = failure_limit
        self.flood_on_limit = flood_on_limit

    async def inspect_known(self, handles, *, recent_message_limit):
        self.calls.append((tuple(handles), recent_message_limit))
        if recent_message_limit == self.flood_on_limit:
            raise TelegramFloodWaitError(3600)
        if recent_message_limit == self.failure_limit:
            raise RuntimeError("read-only transport temporarily unavailable")
        return [
            TelegramKnownCommunityInspection(
                handle, "VERIFIED",
                TelegramCommunitySnapshot(
                    entity_id=100 + int(handle[-1]),
                    username=handle,
                    title=f"Founders {handle}",
                    kind=TelegramSurfaceKind.GROUP,
                    url=f"https://t.me/{handle}",
                    about="Community for founders",
                    reply_surface=SurfaceAvailability.AVAILABLE,
                    standalone_post_surface=SurfaceAvailability.AVAILABLE,
                    source_checked_at=datetime(2026, 10, 19, tzinfo=UTC),
                    recent_context=tuple(
                        TelegramRecentContext(
                            message_id=501 - index,
                            text=f"Post {501 - index} from {handle}",
                            published_at=datetime(2026, 10, 19, tzinfo=UTC),
                            url=f"https://t.me/{handle}/{501 - index}",
                        )
                        for index in range(recent_message_limit)
                    ),
                ),
            )
            for handle in handles
        ]

    async def discover_public(self, *args, **kwargs):
        raise AssertionError("Existing community inspection must not search new groups")


@pytest.mark.asyncio
async def test_mixed_batch_reads_one_latest_per_confirmed_peer():
    store, product = MemoryRuntimeStateStore(), _product()
    for i in range(3):
        _stored(store, product.id, f"founders{i}", 100 + i)
    key = f"{product.id}:entity:101"
    unconfirmed = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key)
    unconfirmed["audience_fit"] = {"confirmed": False}
    unconfirmed["metadata"]["community_fit_pass"] = False
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, unconfirmed)
    transport = MixedBatchTransport()
    connector = TelegramResearchConnector(transport, known_handle_limit=3)
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=connector, store=store
    )

    candidates = await adapter.refresh_registered(product, [_icp()])
    assert transport.calls == [
        (("founders0", "founders2"), 1),
        (("founders1",), 4),
    ]
    refreshed = {c.metadata["handle"]: c for c in candidates}
    for handle in ("founders0", "founders2"):
        assert refreshed[handle].metadata["registry_refresh_status"] == "VERIFIED"
        assert refreshed[handle].metadata["action_target_url"] == f"https://t.me/{handle}"
        assert refreshed[handle].metadata["action_target_specific"] is False
        assert refreshed[handle].metadata["action_target_mode"] == "STANDALONE_POST"
        assert refreshed[handle].metadata["actionability"] == "NEEDS_PREFLIGHT"
    assert refreshed["founders1"].metadata["registry_refresh_status"] == "VERIFIED"
    cursor = store.get("telegram_registered_native_refresh_cursor", str(product.id))
    assert cursor["last_batch_latest_only"] is False
    assert cursor["last_batch_latest_handles"] == ["founders0", "founders2"]
    assert cursor["last_batch_context_handles"] == ["founders1"]


@pytest.mark.asyncio
async def test_confirmed_peer_failure_does_not_erase_unconfirmed_success():
    store, product = MemoryRuntimeStateStore(), _product()
    for i in range(2):
        _stored(store, product.id, f"founders{i}", 100 + i)
    key = f"{product.id}:entity:101"
    unconfirmed = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key)
    unconfirmed["audience_fit"] = {"confirmed": False}
    unconfirmed["metadata"]["community_fit_pass"] = False
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, unconfirmed)

    transport = MixedBatchTransport(failure_limit=1)
    connector = TelegramResearchConnector(transport)
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=connector, store=store
    )
    candidates = await adapter.refresh_registered(product, [_icp()])
    results = {c.metadata["handle"]: c.metadata for c in candidates}
    assert results["founders0"]["registry_refresh_status"] == "RETRYABLE_FAILED"
    assert results["founders0"]["registry_refresh_error_type"] == "RuntimeError"
    assert results["founders1"]["registry_refresh_status"] == "VERIFIED"
    assert results["founders1"].get("registry_refresh_error_type") is None
    assert transport.calls == [(("founders0",), 1), (("founders1",), 4)]


@pytest.mark.asyncio
async def test_second_inspection_floodwait_keeps_batch_pending():
    store, product = MemoryRuntimeStateStore(), _product()
    for i in range(2):
        _stored(store, product.id, f"founders{i}", 100 + i)
    key = f"{product.id}:entity:101"
    unconfirmed = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key)
    unconfirmed["audience_fit"] = {"confirmed": False}
    unconfirmed["metadata"]["community_fit_pass"] = False
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, unconfirmed)

    transport = MixedBatchTransport(flood_on_limit=4)
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(transport),
        store=store,
    )
    results = await adapter.refresh_registered(
        product, [_icp()], now=datetime(2026, 10, 19, tzinfo=UTC)
    )
    assert transport.calls == [(("founders0",), 1), (("founders1",), 4)]
    assert all(
        c.metadata["registry_refresh_status"] == "RETRYABLE_FAILED"
        for c in results
    )
    cursor = store.get("telegram_registered_native_refresh_cursor", str(product.id))
    assert cursor["rotation"] == ["founders0", "founders1"]
    assert cursor["last_batch_error_type"] == "TELEGRAM_FLOOD_WAIT"


@pytest.mark.asyncio
async def test_connector_latest_only_reads_one_while_unknown_peers_keep_four():
    transport = FakeReadOnlyTransport()
    connector = TelegramResearchConnector(transport)
    await connector.inspect_latest_known(["founders0", "founders1"])
    await connector.inspect_known(["founders2"])
    assert transport.calls == [
        ("inspect_known", ("founders0", "founders1"), 1),
        ("inspect_known", ("founders2",), 4),
    ]


@pytest.mark.asyncio
async def test_known_publisher_ban_prevents_latest_post_read_and_preserves_audience_fit():
    from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory

    store = MemoryRuntimeStateStore()
    product = _product()
    project = uuid4()
    _stored(store, product.id, "peer1", 101)
    store.put(
        "customer_acquisition_projects",
        str(project),
        {
            "id": str(project),
            "product_id": str(product.id),
            "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        },
    )
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 100})
    memory = TelegramCommunityRestrictionMemory(store)
    memory.remember(project, "peer1", reason="ACCOUNT_BANNED_IN_COMMUNITY")
    connector = FakeKnownPeerConnector()
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store, research_connector=connector)
    rows = await adapter.refresh_registered(product, [_icp()])
    assert connector.calls == []
    assert len(rows) == 1
    assert rows[0].metadata["community_fit_pass"] is True
    assert rows[0].metadata["action_target_url"] is None
    assert rows[0].metadata["community_only_reason"] == "PUBLISHER_ACCESS_NO_WRITE_ACCESS"
