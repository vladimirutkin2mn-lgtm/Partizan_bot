from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_linked_community_leads import stage_linked_community_leads


def save_peer(registry, product, handle, **fields):
    registry.upsert(
        product_id=product,
        canonical_key=f"telegram:{handle}:community",
        kind="CHANNEL",
        title=handle,
        url=f"https://t.me/{handle}",
        metadata={
            "handle": handle,
            "audience_decision": "CONFIRMED",
            "native_research_status": "VERIFIED",
            "source_checked_at": datetime.now(UTC).isoformat(),
            **fields,
        },
    )


def test_stages_only_new_public_peers_from_confirmed_native_evidence():
    store, product = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    save_peer(registry, product, "alreadyseen", audience_decision="REJECTED")
    save_peer(registry, product, "unqualified", audience_decision="UNKNOWN", about="t.me/notfromhere")
    save_peer(registry, uuid4(), "otherproject", about="t.me/crossproject")
    save_peer(
        registry,
        product,
        "sourcechannel",
        about=(
            "t.me/sourcechannel t.me/ALREADYSEEN t.me/+private t.me/joinchat/invite "
            "t.me/socks?x=y t.me/example_bot https://example.com/t.me/unrelated t.me/aboutgroup"
        ),
        recent_context=[
            {"message_id": 41, "text": "t.me/outdatedgroup"},
            {
                "message_id": 42,
                "text": "t.me/newgroup/915",
                "linked_post_urls": ["https://t.me/othergroup/22"],
            },
        ],
    )
    assert stage_linked_community_leads(store, product, limit=2) == 2
    assert stage_linked_community_leads(store, product, limit=2) == 1
    assert stage_linked_community_leads(store, product) == 0
    rows = {r["metadata"]["handle"]: r for r in registry.list_for_product(product)}
    assert rows.keys() == {
        "alreadyseen",
        "unqualified",
        "sourcechannel",
        "newgroup",
        "othergroup",
        "aboutgroup",
    }
    for handle in ("newgroup", "othergroup", "aboutgroup"):
        evidence = registry.hydrate_metadata(rows[handle])
        assert evidence["audience_decision"] == "UNKNOWN"
        assert evidence["native_research_status"] == "NOT_CHECKED"
        assert not evidence["action_target_url"] and not evidence["publisher_permission_verified"]
        assert rows[handle]["metadata"]["linked_from_handle"] == "sourcechannel"


def test_hidden_destinations_share_limit_and_do_not_inherit_access_or_audience():
    store, product = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    save_peer(registry, product, "unqualified", audience_decision="UNKNOWN",
              recent_context=[{"message_id": 1, "linked_community_urls": ["https://t.me/ignored"]}])
    save_peer(registry, product, "sourcechannel", recent_context=[
        {"message_id": 50, "linked_community_urls": ["https://t.me/old_advert"]},
        {"message_id": 51, "text": "t.me/visiblelink", "linked_post_urls": ["https://t.me/first_post/17"],
         "linked_community_urls": ["https://t.me/visiblelink", "https://t.me/partner_channel",
                                   "https://t.me/second_partner"]},
    ])
    assert stage_linked_community_leads(store, product) == 3
    targets = {row["metadata"]["handle"]: row for row in registry.list_for_product(product)}
    assert set(targets) == {"sourcechannel", "unqualified", "first_post", "partner_channel", "visiblelink"}
    ref = registry.hydrate_metadata(targets["partner_channel"])
    assert ref["audience_decision"] == "UNKNOWN" and ref["native_research_status"] == "NOT_CHECKED"
    assert not ref.get("action_target_url") and not ref.get("publisher_permission_verified")
    assert stage_linked_community_leads(store, product) == 1
    assert stage_linked_community_leads(store, product) == 0


def test_workspace_keeps_additional_search_through_cooldowns_and_main_runs():
    store, project, product = MemoryRuntimeStateStore(), uuid4(), uuid4()
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), {"id": str(project), "product_id": str(product)})
    now = datetime.now(UTC)
    for index, checked in enumerate((True, False)):
        queue = TelegramDiscoveryStageQueue(
            store, product, supplemental=True, now=now + timedelta(minutes=index)
        )
        queue.mark("registry", "SKIPPED_OTHER_SOURCE", reason="PERIODIC_PROSPECTING")
        queue.record_linked_leads(2 if checked else 0)
        queue.mark(
            "native",
            "COMPLETED" if checked else "DEFERRED_COOLDOWN",
            reason="NO_NEW_COMMUNITIES" if checked else "NATIVE_QUERY_ALREADY_ATTEMPTED",
            query="gardening" if checked else None,
        )
        queue.mark("catalog", "SKIPPED_DISABLED", reason="DISABLED")
        queue.mark("paid", "NOT_APPLICABLE", reason="PERIODIC_PROSPECTING")
    main = TelegramDiscoveryStageQueue(store, product, now=now + timedelta(hours=1))
    main.start()
    result = CustomerTelegramDiscoveryService(store).for_project(project)
    assert result.last_run_at == main.started_at
    extra = result.additional_community_search
    assert extra.complete and extra.started_at == now
    assert extra.stages[0].linked_community_count == 2
    assert extra.stages[1].search_query == "gardening"
    assert not CustomerTelegramDiscoveryService(store).for_project(uuid4()).additional_community_search
