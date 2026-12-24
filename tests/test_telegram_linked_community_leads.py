from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_linked_community_leads import scan_linked_communities, stage_linked_community_leads
from app.telegram_public_post_links import canonical_public_post, message_references
from app.telegram_publisher_access import TelegramPublisherAccessGate


def save_peer(registry, product, handle, *, kind="CHANNEL", **fields):
    registry.upsert(
        product_id=product,
        canonical_key=f"telegram:{handle}:community",
        kind=kind,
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


def test_scan_explains_every_link_across_the_full_pass_without_exceeding_budget(monkeypatch):
    store, product = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    monkeypatch.setattr(TelegramPublisherAccessGate, "restricted_handles", lambda *_: {"noaccess"})
    save_peer(registry, product, "knownpeer", audience_decision="REJECTED", about="t.me/excluded")
    save_peer(registry, product, "unverified", native_research_status="NOT_CHECKED", about="t.me/skipthis")
    save_peer(registry, uuid4(), "different", about="t.me/otherproject")
    save_peer(registry, product, "sourcechannel",
              about="t.me/sourcechannel t.me/knownpeer t.me/NOACCESS t.me/lastpeer t.me/share?url=hidden",
              recent_context=[
                  {"message_id": 4, "text": "t.me/oldpeer", "linked_url_exclusions": {"private": 25}},
                  {"message_id": 5, "text": "t.me/new_channel/7 t.me/second_peer t.me/+secret",
                   "linked_post_urls": ["https://t.me/new_channel/7", "https://t.me/third_peer/1"],
                   "linked_community_urls": ["https://t.me/NEW_channel", "https://t.me/fourth_peer"],
                   "linked_url_exclusions": {"bot": 1, "private": 1}},
              ])
    # The latest text and its stored canonical representation describe one physical link.
    scan = scan_linked_communities(store, product)
    assert scan.handles == ("new_channel", "second_peer", "third_peer")
    assert scan.diagnostics == {
        "sources": 1, "found": 13, "added": 3, "duplicate": 1, "deferred": 2, "bot": 1,
        "private": 2, "unsupported": 1, "restricted": 1, "known": 1, "self_link": 1,
    }
    assert len(registry.list_for_product(product)) == 6
    later = scan_linked_communities(store, product)
    assert later.handles == ("fourth_peer", "lastpeer")
    assert later.diagnostics == {**scan.diagnostics, "known": 4, "added": 2, "deferred": 0}
    assert scan_linked_communities(store, product).diagnostics == {
        **scan.diagnostics, "known": 6, "added": 0, "deferred": 0,
    }


def test_no_sources_no_links_and_old_checkpoints_are_distinct():
    store, project, product = MemoryRuntimeStateStore(), uuid4(), uuid4()
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), {"id": str(project), "product_id": str(product)})
    service = CustomerTelegramDiscoveryService(store)
    queue = TelegramDiscoveryStageQueue(store, product)
    queue.mark("registry", "SKIPPED_NO_CANDIDATES", reason="EMPTY_REGISTRY")
    queue.record_linked_leads(0)
    assert "link_diagnostics" not in service.for_project(project).stages[0].model_dump()
    for sources in (0, 1):
        scan = scan_linked_communities(store, product)
        queue.record_linked_leads(0, diagnostics=scan.diagnostics)
        view = service.for_project(project).stages[0]
        assert view.link_diagnostics["sources"] == sources
        assert view.link_diagnostics["found"] == 0
        assert view.linked_community_count == 0
        save_peer(TelegramCommunityRegistry(store), product, "confirmedpeer", about="No links here")
    # Incomplete checkpoints, mixed sources and untrusted fields never turn into owner-facing evidence.
    registry = queue.snapshot()["stages"][0]
    for invalid in ({"added": 0}, {**scan.diagnostics, "token": "must-not-be-stored"},
                    {**scan.diagnostics, "found": True}, {**scan.diagnostics, "found": 1},
                    {**scan.diagnostics, "known": -1}, {**scan.diagnostics, "found": 1, "added": 1}):
        queue.record_linked_leads(0, diagnostics=invalid)
        assert "link_diagnostics" not in queue.snapshot()["stages"][0]
        stages = service._public_stages({"stages": [
            {**registry, "link_diagnostics": invalid}, {**registry, "stage": "native"},
        ]})
        assert all("link_diagnostics" not in item.model_dump() for item in stages)


def test_competing_registry_reservation_is_counted_once_as_known(monkeypatch):
    store, product = MemoryRuntimeStateStore(), uuid4()
    save_peer(TelegramCommunityRegistry(store), product, "sourcechannel",
              about="t.me/partner_channel t.me/partner_channel/12")
    monkeypatch.setattr(TelegramCommunityRegistry, "stage_public_handle_if_new", lambda *a, **kw: False)
    report = scan_linked_communities(store, product)
    assert report.handles == ()
    assert report.diagnostics["known"] == report.diagnostics["duplicate"] == 1
    assert report.diagnostics["found"] == 2


def test_extra_channel_posts_share_limits_after_every_latest_post_and_description():
    store, product = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    timestamp = (datetime.now(UTC) - timedelta(days=13)).isoformat()
    save_peer(registry, product, "sourcechannel", recent_context=[
        {"message_id": 10, "published_at": timestamp, "text": "t.me/extra_peer/1 t.me/latest_peer",
         "linked_post_urls": ["https://t.me/extra_peer/1"], "linked_url_exclusions": {"private": 1}},
        {"message_id": 12, "text": "t.me/latest_peer"},
        {"message_id": 11, "published_at": timestamp, "linked_community_urls": ["https://t.me/from_button"]},
        {"message_id": 11, "published_at": timestamp, "text": "t.me/duplicate_snapshot"},
    ])
    save_peer(registry, product, "anotherchannel", about="t.me/from_description")
    first = scan_linked_communities(store, product)
    assert set(first.handles[:2]) == {"latest_peer", "from_description"}
    assert first.handles[2] == "from_button"
    assert first.diagnostics == {
        "sources": 2, "found": 6, "added": 3, "duplicate": 1, "deferred": 1, "bot": 0,
        "private": 1, "unsupported": 0, "restricted": 0, "known": 0, "self_link": 0,
    }
    assert scan_linked_communities(store, product).handles == ("extra_peer",)
    assert scan_linked_communities(store, product).handles == ()
    row = next(row for row in registry.list_for_product(product) if row["metadata"]["handle"] == "extra_peer")
    evidence = registry.hydrate_metadata(row)
    assert evidence["audience_decision"] == "UNKNOWN" and evidence["native_research_status"] == "NOT_CHECKED"
    assert not evidence["action_target_url"] and not evidence["publisher_permission_verified"]


def test_ignore_old_ambiguous_and_future_channel_posts_and_all_previous_group_messages():
    store, product = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    now = datetime.now(UTC)
    timestamps = [
        None, "unparseable", (now - timedelta(days=15)).isoformat(), (now + timedelta(hours=1)).isoformat(),
        now.replace(tzinfo=None).isoformat(),
    ]
    save_peer(registry, product, "sourcechannel", recent_context=[
        {"message_id": 50},
        *({"message_id": index, "published_at": stamp, "text": "t.me/rejected_post"}
          for index, stamp in enumerate(timestamps, 1)),
    ])
    for handle, kind, decision in (
        ("publicgroup", "GROUP", "CONFIRMED"), ("unconfirmed", "CHANNEL", "UNKNOWN"),
    ):
        save_peer(registry, product, handle, kind=kind, audience_decision=decision, recent_context=[
            {"message_id": 1, "published_at": now.isoformat(), "text": "t.me/previous_peer"},
            {"message_id": 2, "text": "t.me/from_latest"},
        ])
    scan = scan_linked_communities(store, product)
    assert scan.handles == ("from_latest",)
    assert scan.diagnostics["sources"] == 2 and scan.diagnostics["found"] == 1


def test_preview_links_from_buttons_and_entities_produce_only_unverified_public_peers():
    preview = "https://t.me/s/First_Peer/123"
    message = SimpleNamespace(
        entities=[SimpleNamespace(url=preview + "?utm_source=secret")],
        buttons=[[SimpleNamespace(url=url) for url in (
            "t.me/s/Second_Peer/2", "https://t.me/first_peer", "https://t.me/s/source_peer/1",
            "https://t.me/s/offer_bot/10", "https://t.me/s/share/123", "https://t.me/s/joinchat/123",
            "https://t.me/s/+invite/33", "https://t.me/s/c/123/5", "https://t.me/s/evilpeer/0",
            "https://t.me/s/evilpeer/11/more", "https://t.me/s/evilpeer/-1", "http://t.me/s/plaintext/1",
            "https://t.me@example.org/s/fakepeer/9", "https://t.me:443/s/fakepeer/9",
        )]],
    )
    posts, communities, dropped = message_references(message, own_handle="source_peer")
    assert canonical_public_post(preview) is None and posts == ()
    assert communities == ("https://t.me/first_peer", "https://t.me/second_peer")
    assert dropped["self_link"] == dropped["duplicate"] == dropped["bot"] == 1
    assert "secret" not in str(dropped) and "invite" not in str(dropped)
