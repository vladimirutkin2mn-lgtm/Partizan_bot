from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.action_drafting import DistributionActionDraftingService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_publisher_access import TelegramPublisherAccessGate


def setup_publisher(store, product=None, project=None, account=100):
    product, project = product or uuid4(), project or uuid4()
    store.put(
        "customer_acquisition_projects",
        str(project),
        {
            "id": str(project),
            "product_id": str(product),
            "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        },
    )
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": account})
    store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
    return product, project


def test_scoped_ban_survives_same_account_reconnect_but_not_another_publisher():
    store = MemoryRuntimeStateStore()
    product, project = setup_publisher(store)
    memory = TelegramCommunityRestrictionMemory(store)
    memory.remember(project, "Example", reason="WRITE_FORBIDDEN")
    setup_publisher(store, product, project, account=200)
    assert memory.get(project, "example") is None
    setup_publisher(store, product, project, account=100)
    assert memory.get(project, "example")["reason"] == "WRITE_FORBIDDEN"
    assert "telegram_user_id" not in memory.get(project, "example")


def test_unscoped_legacy_restriction_requires_review_instead_of_silent_clear():
    store = MemoryRuntimeStateStore()
    project = uuid4()
    memory = TelegramCommunityRestrictionMemory(store)
    memory.remember(project, "example", reason="ACCOUNT_BANNED_IN_COMMUNITY")
    setup_publisher(store, project=project, account=200)
    assert memory.get(project, "example")["account_scope_unverified"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_name,expected",
    [
        ("UserBannedInChannelError", "NO_WRITE_ACCESS"),
        ("ChatWriteForbiddenError", "NO_WRITE_ACCESS"),
        ("ChannelPrivateError", "PRECHECK_FAILED"),
        ("TimeoutError", "PRECHECK_FAILED"),
    ],
)
async def test_community_preflight_never_reads_post_and_only_retains_confirmed_denials(error_name, expected):
    store = MemoryRuntimeStateStore()
    _, project = setup_publisher(store)
    memory = TelegramCommunityRestrictionMemory(store)
    calls = []
    error = type(error_name, (Exception,), {})

    class Client:
        async def connect(self):
            calls.append("connect")

        async def disconnect(self):
            calls.append("disconnect")

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=100)

        async def get_entity(self, handle):
            return SimpleNamespace(megagroup=False)

        async def get_messages(self, *args, **kwargs):
            raise AssertionError("must not fetch posts before account write access")

    async def access(client, entity):
        raise error()

    service = TelegramOpportunityPreflightService(
        restriction_memory=memory,
        session_provider=lambda _: "fake",
        client_factory=lambda _: Client(),
        access_checker=access,
    )
    result = await service.check_community(project, "example")
    assert result.status == expected
    assert (memory.get(project, "example") is not None) is (expected == "NO_WRITE_ACCESS")
    assert memory.latest_access(project, "example")["status"] == expected
    assert calls == ["connect", "disconnect"]
    if expected == "NO_WRITE_ACCESS":
        calls.clear()
        await service.check_community(project, "example")
        assert not calls, "known denial must short circuit before Telegram I/O"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["NO_WRITE_ACCESS", "JOIN_REQUIRED", "PRECHECK_FAILED"])
@pytest.mark.parametrize("method", ["_draft_single", "auto_prepare_variants"])
async def test_retained_ready_play_cannot_reach_selector_or_llm_without_fresh_access(
    monkeypatch, status, method
):
    store = MemoryRuntimeStateStore()
    product_id, project = setup_publisher(store)
    calls = []

    class Preflight:
        async def check_community(self, project_id, handle):
            assert project_id == project
            calls.append("community")
            return SimpleNamespace(status=status, reason="current access check")

        async def check_target(self, *args):
            raise AssertionError("no target lookup after denied community access")

    class Selector:
        def select(self, *args):
            raise AssertionError("no post analysis or target selection before current access")

    class Composer:
        async def compose(self, **kwargs):
            raise AssertionError("no LLM before current access")

    gate = TelegramPublisherAccessGate(store, Preflight())
    service = DistributionActionDraftingService(Selector(), Composer(), publisher_access_gate=gate)
    opportunity = SimpleNamespace(
        metadata={"handle": "example", "action_target_url": "https://t.me/example/1"}
    )
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity", lambda _: opportunity
    )
    play = SimpleNamespace(status="READY", platform="TELEGRAM", action_type="COMMENT", opportunity_id=uuid4())
    with pytest.raises(ValueError, match=status):
        await getattr(service, method)(product=SimpleNamespace(id=product_id), play=play)
    assert calls == ["community"]
    assert store.get("customer_telegram_automation_authorization", str(project))["status"] == "PAUSED"


@pytest.mark.asyncio
async def test_publisher_connection_mismatch_does_not_save_a_false_ban():
    store = MemoryRuntimeStateStore()
    _, project = setup_publisher(store)
    memory = TelegramCommunityRestrictionMemory(store)

    class Client:
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=999)

        async def get_entity(self, *args):
            raise AssertionError("wrong account must stop before reading community")

    service = TelegramOpportunityPreflightService(
        restriction_memory=memory,
        session_provider=lambda _: "fake",
        client_factory=lambda _: Client(),
    )
    result = await service.check_community(project, "example")
    assert result.status == "PRECHECK_FAILED"
    assert result.reason == "PUBLISHER_ACCOUNT_CHANGED"
    assert memory.get(project, "example") is None


def test_confirmed_restriction_invalidates_all_current_community_targets_and_owned_plays():
    store = MemoryRuntimeStateStore()
    product, project = setup_publisher(store)
    _, foreign_project = setup_publisher(store)
    for name, owner, url, status in [
        ("one", project, "https://t.me/example/1", "ACTIVE"),
        ("two", project, "https://t.me/example/2", "ACTIVE"),
        ("published", project, "https://t.me/example/3", "PUBLISHED"),
        ("other", project, "https://t.me/another/1", "ACTIVE"),
        ("foreign", foreign_project, "https://t.me/example/1", "ACTIVE"),
    ]:
        store.put(
            "customer_live_opportunities",
            f"{owner}:{name}",
            {
                "project_id": str(owner),
                "opportunity_id": name,
                "url": url,
                "status": status,
            },
        )
    # Real historical opportunity records do not necessarily carry product_id.
    store.put(
        "audience_distribution_opportunity",
        "opportunity",
        {
            "id": "opportunity",
            "url": "https://t.me/example",
            "metadata": {"handle": "example"},
        },
    )
    store.put(
        "distribution_play_generation",
        str(product),
        {
            "plays": [{"opportunity_id": "opportunity", "status": "READY", "blockers": []}],
            "ready_count": 1,
            "blocked_count": 0,
        },
    )
    memory = TelegramCommunityRestrictionMemory(store)
    memory.remember(project, "example", reason="WRITE_FORBIDDEN")
    for name in ("one", "two"):
        assert (
            store.get("customer_live_opportunities", f"{project}:{name}")["publishability"]
            == "NO_WRITE_ACCESS"
        )
    assert store.get("customer_live_opportunities", f"{project}:published")["status"] == "PUBLISHED"
    assert store.get("customer_live_opportunities", f"{project}:other")["status"] == "ACTIVE"
    assert store.get("customer_live_opportunities", f"{foreign_project}:foreign")["status"] == "ACTIVE"
    plays = store.get("distribution_play_generation", str(product))
    assert plays["plays"][0]["status"] == "BLOCKED"
    assert plays["ready_count"] == 0
    assert plays["blocked_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["NO_WRITE_ACCESS", "JOIN_REQUIRED", "PRECHECK_FAILED"])
async def test_new_peer_access_failure_stops_semantic_llm_without_rejecting_the_audience(monkeypatch, status):
    from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter

    store = MemoryRuntimeStateStore()
    product, _ = setup_publisher(store)

    class Preflight:
        async def check_community(self, *args):
            return SimpleNamespace(status=status, public_dict=lambda: {"status": status})

    gate = TelegramPublisherAccessGate(store, Preflight())
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        store=store,
        use_default_research_connector=False,
        publisher_access_gate=gate,
    )
    adapter._product_id = product
    adapter._fit_product = SimpleNamespace(id=product)

    async def forbidden(**kwargs):
        raise AssertionError("semantic LLM called before publisher access")

    monkeypatch.setattr(adapter._semantic_fit, "evaluate", forbidden)
    metadata = {"audience_decision": "UNKNOWN"}
    await adapter._assess_audience(metadata, "Example", "example")
    assert metadata["audience_decision"] == "UNKNOWN"
    assert metadata["actionability"] == "RESEARCH_ONLY"
    assert metadata["action_target_url"] is None


@pytest.mark.asyncio
async def test_paused_automation_still_allows_read_only_checks_before_manual_drafting():
    store = MemoryRuntimeStateStore()
    product, project = setup_publisher(store)
    calls = []

    class Preflight:
        async def check_community(self, *args):
            calls.append("community")
            return SimpleNamespace(status="READY")

        async def check_target(self, *args):
            calls.append("target")
            return SimpleNamespace(status="READY")

    gate = TelegramPublisherAccessGate(store, Preflight())
    play = SimpleNamespace(platform="TELEGRAM", action_type="COMMENT")
    opportunity = SimpleNamespace(
        metadata={"handle": "example", "action_target_url": "https://t.me/example/1"}
    )
    await gate.require_target(product, play, opportunity, project_id=project)
    assert calls == ["community", "target"]
    assert store.get("customer_telegram_automation_authorization", str(project))["status"] == "PAUSED"


@pytest.mark.asyncio
async def test_matching_account_check_refreshes_the_shown_name_but_not_the_session():
    from app.runtime_store import get_runtime_store

    store = get_runtime_store()
    _, project = setup_publisher(store)
    key = str(project)
    record = store.get("customer_telegram_connection", key)
    record = {**record, "display_name": "Old", "secret_reference": "ref"}
    store.put("customer_telegram_connection", key, record)

    class Client:
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=100, first_name="Renamed", last_name=None, username="renamed")

        async def get_entity(self, handle):
            return SimpleNamespace(megagroup=False)

    async def access(client, entity):
        return SimpleNamespace(status="READY", error_type=None, linked_chat_id=None)

    try:
        service = TelegramOpportunityPreflightService(
            restriction_memory=TelegramCommunityRestrictionMemory(store),
            session_provider=lambda _: "fake",
            client_factory=lambda _: Client(),
            access_checker=access,
        )
        assert (await service.check_community(project, "example")).status == "READY"
        saved = store.get("customer_telegram_connection", key)
        assert (saved["display_name"], saved["username"]) == ("Renamed", "renamed")
        assert saved["secret_reference"] == "ref" and saved["status"] == "ACTIVE"
    finally:
        store.delete("customer_telegram_connection", key)
        store.delete("customer_acquisition_projects", key)
        store.delete("customer_telegram_automation_authorization", key)
