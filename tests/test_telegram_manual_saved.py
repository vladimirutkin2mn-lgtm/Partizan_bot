from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_manual_saved import run_links, run_posts
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_research import (
    SurfaceAvailability,
    TelegramCommunitySnapshot,
    TelegramFloodWaitError,
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramResearchConnector,
    TelegramSurfaceKind,
    UnavailableTelegramResearchTransport,
)

NOW = datetime(2026, 12, 26, 10, tzinfo=UTC)


def _inspection(peer, *, number=42, age=1, kind=TelegramSurfaceKind.CHANNEL, handle=None):
    handle = handle or f"channel{peer}"
    url = f"https://t.me/{handle}"
    message = TelegramRecentContext(
        message_id=number, text="News t.me/NextPeer", url=f"{url}/{number}",
        published_at=NOW - timedelta(days=age), linked_community_urls=("https://t.me/frombutton",),
    )
    snapshot = TelegramCommunitySnapshot(
        entity_id=peer, kind=kind, username=handle, title="News", url=url, source_checked_at=NOW,
        recent_context=(message,), comment_surface=SurfaceAvailability.AVAILABLE,
    )
    return TelegramKnownCommunityInspection(handle, "VERIFIED", snapshot)


class _Transport:
    def __init__(self):
        self.calls = []
        self.error = None
        self.results = []

    async def inspect_known(self, handles, *, recent_message_limit):
        self.calls.append((handles, recent_message_limit))
        if self.error:
            raise self.error
        return self.results


@pytest.fixture
def setup():
    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(id=uuid4())
    transport = _Transport()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        store=store, research_connector=TelegramResearchConnector(transport, known_handle_limit=5),
    )

    def save(peer, *, kind="CHANNEL", **extra):
        handle = f"channel{peer}"
        return adapter._registry.upsert(
            product_id=product.id, canonical_key=f"telegram:{peer}:community",
            kind=kind, title=handle, url=f"https://t.me/{handle}",
            metadata={
                "handle": handle, "telegram_entity_id": peer, "surface_kind": kind,
                "audience_decision": "CONFIRMED", "native_research_status": "VERIFIED",
                "source_checked_at": (NOW - timedelta(days=3)).isoformat(),
                "recent_context": [{"message_id": 41}], **extra,
            },
        )

    async def check():
        return await run_posts(adapter, product, [SimpleNamespace(title="Readers")], now=NOW)

    return SimpleNamespace(
        store=store, product=product.id, transport=transport, adapter=adapter, save=save, check=check,
    )


async def test_new_latest_post_persists_once_and_links_require_a_separate_request(setup):
    setup.save(1)
    setup.save(2, recent_context=[{"message_id": "42"}])
    setup.save(3, recent_context=[], action_target_url="https://t.me/channel3/45")
    setup.transport.results = [_inspection(1), _inspection(2), _inspection(3)]
    report = await setup.check()
    assert report == {
        "status": "COMPLETED", "reason": "POSTS_CHECKED", "attempted": True, "checked": 3,
        "found": 3, "added": 1, "handles": ["channel1"],
    }
    assert setup.transport.calls == [(["channel1", "channel2", "channel3"], 1)]
    assert await setup.check() == {**report, "added": 0, "handles": []}
    assert len(setup.adapter._registry.list_for_product(setup.product)) == 3
    assert run_links(setup.store, setup.product) == {
        "status": "COMPLETED", "reason": "LINKS_SCANNED", "attempted": False, "checked": 3,
        "found": 2, "added": 2, "handles": ["nextpeer", "frombutton"],
    }
    assert len(setup.transport.calls) == 2
    repeat = run_links(setup.store, setup.product)
    assert repeat["added"] == 0 and repeat["rejected"] == {"KNOWN": 2}
    for name in ("telegram_registered_native_refresh_cursor", "audience_distribution_map",
                 "distribution_play_generation", "customer_telegram_automation_authorization"):
        assert not setup.store.list_namespace(name)


async def test_public_current_confirmed_channels_only_with_account_bound_access(setup):
    project = uuid4()
    store = setup.store
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(setup.product),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 123})
    gate = setup.adapter._publisher_access.restrictions
    setup.save(1, kind="GROUP")
    setup.save(2, audience_decision="UNKNOWN")
    setup.save(3, access_state="JOIN_REQUIRED")
    setup.save(4, native_research_status="NOT_CHECKED")
    setup.save(5)
    setup.save(6)
    setup.save(7)
    for peer in range(1, 7):
        gate.observe_preflight(project, SimpleNamespace(handle=f"channel{peer}", status="READY"),
                               account_key=gate.account_key(project))
    gate.remember(project, "channel5", reason="WRITE_FORBIDDEN")
    setup.transport.results = [_inspection(6)]
    assert (await setup.check())["handles"] == ["channel6"]
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 222})
    assert await setup.check() == {"status": "SKIPPED", "reason": "NO_ELIGIBLE_CHANNELS", "attempted": False}
    assert setup.transport.calls == [(["channel6"], 1)]


async def test_manual_rotation_keeps_going_past_errors_without_accepting_changed_identities(setup):
    for peer in range(1, 6):
        setup.save(peer)
    setup.transport.results = [
        _inspection(99, handle="channel1"), _inspection(2, kind=TelegramSurfaceKind.GROUP), _inspection(3),
    ]
    assert await setup.check() == {
        "status": "FAILED", "reason": "PARTIAL_INSPECTION", "attempted": True,
        "checked": 1, "found": 1, "added": 1, "handles": ["channel3"],
    }
    setup.transport.results = [_inspection(4, age=15), _inspection(5, age=-1), _inspection(1, number=41)]
    report = await setup.check()
    assert report["checked"] == 3 and report["found"] == 1 and report["added"] == 0
    assert setup.transport.calls[-1] == (["channel4", "channel5", "channel1"], 1)
    assert not setup.store.list_namespace("telegram_registered_native_refresh_cursor")


async def test_shared_flood_wait_and_missing_connector_do_not_attempt_a_read(setup):
    setup.save(1)
    setup.transport.error = TelegramFloodWaitError(141)
    due = NOW + timedelta(seconds=141)
    expected = {"status": "FAILED", "reason": "TELEGRAM_FLOOD_WAIT", "attempted": True,
                "retry_at": due.isoformat()}
    assert await setup.check() == expected
    assert research_flood_wait_until(setup.store, now=NOW) == due
    assert await setup.check() == {**expected, "status": "SKIPPED", "attempted": False}
    assert len(setup.transport.calls) == 1
    assert run_links(setup.store, setup.product)["checked"] == 1
    setup.adapter._research_connector = TelegramResearchConnector(UnavailableTelegramResearchTransport("x"))
    result = await run_posts(setup.adapter, SimpleNamespace(id=setup.product), [], now=due)
    assert result == {"status": "SKIPPED", "reason": "INSPECTION_UNAVAILABLE", "attempted": False}


async def test_transport_failure_does_not_publish_error_or_claim_zero_posts(setup):
    setup.save(1)
    setup.transport.error = ValueError("sensitive provider text")
    assert await setup.check() == {"status": "FAILED", "reason": "INSPECTION_FAILED", "attempted": True}


def test_link_scan_counts_occurrences_but_exposes_only_new_public_handles(setup):
    setup.save(1, about="t.me/onepeer t.me/+private t.me/ONEPEER t.me/twopeer t.me/threepeer t.me/fourpeer")
    assert run_links(setup.store, setup.product) == {
        "status": "COMPLETED", "reason": "LINKS_SCANNED", "attempted": False,
        "checked": 1, "found": 6, "added": 3, "handles": ["onepeer", "twopeer", "threepeer"],
        "rejected": {"PRIVATE": 1, "DUPLICATE": 1, "DEFERRED": 1},
    }
    assert not setup.transport.calls
    for row in setup.adapter._registry.list_for_product(setup.product):
        if row["metadata"]["handle"] != "channel1":
            assert row["metadata"]["audience_decision"] == "UNKNOWN"
            assert row["metadata"]["native_research_status"] == "NOT_CHECKED"
