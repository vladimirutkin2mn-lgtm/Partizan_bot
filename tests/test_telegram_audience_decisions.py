from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_decisions import audience_revision, audience_summary
from app.telegram_audience_semantic_fit import (
    AUDIENCE_FIT_CACHE_NAMESPACE,
    MAX_INPUT_CHARS,
    AudienceFitJudgment,
    TelegramAudienceSemanticFit,
)
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_research import (
    SurfaceAvailability,
    TelegramCommunitySnapshot,
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramSurfaceKind,
    TelethonTelegramResearchTransport,
)


def setup():
    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(
        id=uuid4(),
        status="CONFIRMED",
        name="Product",
        description="FemDom interests",
        market="Russia",
        language="Russian",
        known_audience=["BDSM audience"],
    )
    icps = [
        SimpleNamespace(title="FemDom", pain="Related interests", trigger="Seeking peers", alternatives=[])
    ]
    store.put("icp_generation", str(product.id), {"icps": [vars(icp) for icp in icps]})
    save_product(store, product)
    return store, product, icps


def save_product(store, product):
    body = {**vars(product), "id": str(product.id)}
    body["revision_id"] = product_revision(body)
    store.put("product_intake", str(product.id), {"product": body})


def seed(store, product, *, decision="UNKNOWN", handle="testcommunity", reason=None):
    return TelegramCommunityRegistry(store).upsert(
        product_id=product.id,
        canonical_key=f"telegram:{handle}:community",
        title="Test community",
        url=f"https://t.me/{handle}",
        kind="CHANNEL",
        metadata={
            "handle": handle,
            "product_revision_id": product_revision(vars(product)),
            "community_fit_pass": decision == "CONFIRMED",
            "audience_decision": decision,
            "community_fit_reason": reason
            or ("USER_MANUALLY_CONFIRMED" if decision == "CONFIRMED" else "SEMANTIC_UNRELATED"),
        },
    )


class Native:
    def __init__(self):
        self.calls = []

    async def inspect_known(self, handles):
        self.calls.append(("context", tuple(handles)))
        return self.results(handles)

    async def inspect_latest_known(self, handles):
        self.calls.append(("latest", tuple(handles)))
        return self.results(handles)

    def results(self, handles):
        return [
            TelegramKnownCommunityInspection(
                handle,
                "VERIFIED",
                TelegramCommunitySnapshot(
                    entity_id=42,
                    username=handle,
                    title="Web3 job board",
                    kind=TelegramSurfaceKind.CHANNEL,
                    url=f"https://t.me/{handle}",
                    about="Web3 hiring and experience",
                    comment_surface=SurfaceAvailability.AVAILABLE,
                    linked_discussion_id=99,
                    recent_context=(
                        TelegramRecentContext(
                            message_id=100 + len(self.calls),
                            text="Web3 hiring",
                            published_at=datetime.now(UTC),
                            url=f"https://t.me/{handle}/100",
                        ),
                    ),
                ),
            )
            for handle in handles
        ]

    async def discover(self, **kwargs):
        raise AssertionError("saved-community decisions must not trigger discovery")


def adapter(store, verdict="UNRELATED", *, failure=False):
    native, calls = Native(), []

    async def judge(system, prompt):
        calls.append(prompt)
        if failure:
            raise RuntimeError("synthetic provider failure")
        return AudienceFitJudgment(
            verdict=verdict, confidence=0.98, rationale="Community purpose", evidence=["Web3 hiring"]
        )

    instance = CommunityFirstTelegramDiscoveryAdapter(store=store, research_connector=native)
    instance._semantic_fit = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    return instance, native, calls


@pytest.mark.asyncio
async def test_manual_rejection_wins_over_overlapping_native_handle_compaction(monkeypatch):
    store, product, icps = setup()
    before = seed(store, product, decision="CONFIRMED")
    registry = TelegramCommunityRegistry(store)
    instance, _, calls = adapter(store)
    replace = store.replace_snapshots
    reviewed = False

    def save_with_concurrent_review(changes):
        nonlocal reviewed
        if not reviewed:
            reviewed = True
            registry.review(
                product_id=product.id, canonical_key=before["canonical_key"], title=before["title"],
                url=before["url"], kind=before["kind"], metadata=before["metadata"],
                decision="REJECTED", reason="User reviewed the audience",
            )
        return replace(changes)

    monkeypatch.setattr(store, "replace_snapshots", save_with_concurrent_review)
    assert await instance.refresh_registered(product, icps) == []
    rows = registry.list_for_product(product.id)
    assert reviewed and calls == []
    assert len(rows) == 1
    assert rows[0]["id"].endswith(":entity:42")
    assert registry.hydrate_metadata(rows[0])["audience_decision"] == "REJECTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_unsure_fit_survives_handle_change_but_does_not_apply_to_a_different_peer(legacy):
    store, product, icps = setup()
    instance, _, calls = adapter(store, verdict="INSUFFICIENT")
    fit = instance._semantic_fit
    metadata = {"native_research_status": "VERIFIED", "telegram_entity_id": 42, "about": "Web3 hiring"}
    args = dict(product=product, icp=audience_summary(icps), title="Community", metadata=metadata)
    assert (await fit.evaluate(**args, handle="oldname"))["status"] == "EVALUATED"
    if legacy:
        key = f"{product.id}:entity:42"
        row = store.get(AUDIENCE_FIT_CACHE_NAMESPACE, key)
        store.put(AUDIENCE_FIT_CACHE_NAMESPACE, f"{product.id}:oldname", row)
        store.delete(AUDIENCE_FIT_CACHE_NAMESPACE, key)
    assert (await fit.evaluate(**args, handle="newname"))["status"] == "CACHED"
    assert len(calls) == 1
    metadata["telegram_entity_id"] = 43
    assert (await fit.evaluate(**args, handle="oldname"))["status"] == "EVALUATED"
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["CONFIRMED", "REJECTED"])
async def test_settled_decision_survives_new_posts_and_old_cache_age(decision):
    store, product, icps = setup()
    initial = seed(store, product, decision=decision)
    instance, native, calls = adapter(store)
    for date in (datetime.now(UTC), datetime.now(UTC) + timedelta(days=90)):
        candidates = await instance.refresh_registered(product, icps, now=date)
        assert bool(candidates) is (decision == "CONFIRMED")
    assert calls == []
    final = TelegramCommunityRegistry(store).list_for_product(product.id)[0]
    assert final["audience_fit"]["decided_at"] == initial["audience_fit"]["decided_at"]
    assert native.calls == ([("latest", ("testcommunity",))] * 2 if decision == "CONFIRMED" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict, expected", [("DIRECT", "CONFIRMED"), ("UNRELATED", "REJECTED"), ("ADJACENT", "REJECTED")]
)
async def test_new_verdict_is_saved_once_and_reused(verdict, expected):
    store, product, icps = setup()
    seed(store, product)
    instance, native, calls = adapter(store, verdict)
    await instance.refresh_registered(product, icps)
    await instance.refresh_registered(product, icps)
    rows = TelegramCommunityRegistry(store).list_for_product(product.id)
    assert len(rows) == 1  # Handle-to-entity compaction preserves the decision.
    assert rows[0]["audience_fit"]["status"] == expected
    assert len(calls) == 1
    assert native.calls == [("context", ("testcommunity",))] + (
        [("latest", ("testcommunity",))] if expected == "CONFIRMED" else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_insufficient_evidence_and_provider_errors_are_not_negative_decisions(failure):
    store, product, icps = setup()
    seed(store, product)
    instance, native, calls = adapter(store, "INSUFFICIENT", failure=failure)
    await instance.refresh_registered(product, icps)
    await instance.refresh_registered(product, icps)
    assert len(native.calls) == 2
    assert len(calls) == 1
    assert (
        TelegramCommunityRegistry(store).list_for_product(product.id)[0]["audience_fit"]["status"]
        == "UNKNOWN"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["product", "audience"])
@pytest.mark.parametrize("decision", ["CONFIRMED", "REJECTED"])
async def test_change_of_product_or_audience_invalidates_both_decisions(change, decision):
    store, product, icps = setup()
    seed(store, product, decision=decision)
    if change == "product":
        product.description = "A new product audience"
        save_product(store, product)
    else:
        icps[0].title = "A different audience"
        store.put("icp_generation", str(product.id), {"icps": [vars(icp) for icp in icps]})
    instance, native, calls = adapter(store)
    await instance.refresh_registered(product, icps)
    assert native.calls == [("context", ("testcommunity",))]
    assert len(calls) == 1


def test_icp_order_ids_and_scores_do_not_invalidate_rejection():
    store, product, _ = setup()
    profiles = [
        {"id": "old", "title": "A", "pain": "a", "score": 10},
        {"id": "other", "title": "B", "pain": "b", "score": 1},
    ]
    store.put("icp_generation", str(product.id), {"icps": profiles})
    seed(store, product, decision="REJECTED")
    original = audience_revision(store, product.id)
    for p in profiles:
        p.update(id=str(uuid4()), score=3)
    store.put("icp_generation", str(product.id), {"icps": profiles[::-1]})
    assert audience_revision(store, product.id) == original
    registry = TelegramCommunityRegistry(store)
    assert (
        registry.hydrate_metadata(registry.list_for_product(product.id)[0])["audience_decision"] == "REJECTED"
    )


@pytest.mark.parametrize("decision", ["CONFIRMED", "REJECTED"])
def test_ordinary_native_updates_cannot_flip_decision_but_explicit_review_can(decision):
    store, product, _ = setup()
    row = seed(store, product, decision=decision)
    registry = TelegramCommunityRegistry(store)
    metadata = {
        **row["metadata"],
        "audience_decision": "REJECTED" if decision == "CONFIRMED" else "CONFIRMED",
        "community_fit_reason": "SEMANTIC_RECHECK",
    }
    args = dict(
        product_id=product.id,
        canonical_key=row["canonical_key"],
        title=row["title"],
        url=row["url"],
        kind=row["kind"],
        metadata=metadata,
    )
    assert registry.upsert(**args)["audience_fit"]["status"] == decision
    assert (
        registry.review(**args, decision="UNKNOWN", reason="EXPLICIT_RECONSIDERATION")["audience_fit"][
            "status"
        ]
        == "UNKNOWN"
    )


@pytest.mark.asyncio
async def test_rediscovered_rejected_peer_never_reaches_inspection_or_model():
    store, product, icps = setup()
    seed(store, product, decision="REJECTED")
    instance, native, calls = adapter(store)
    request = instance.build_requests(product, icps[0])[0]
    from app.distribution_types import DistributionPlatform, OpportunityKind
    from app.platform_discovery import PlatformCandidate

    candidate = PlatformCandidate(
        platform=DistributionPlatform.TELEGRAM,
        kind=OpportunityKind.CHANNEL,
        canonical_key="telegram:testcommunity:community",
        title="Test",
        url="https://t.me/testcommunity",
        metadata={"handle": "testcommunity"},
        hits=[],
    )
    assert await instance.enrich_candidates(request, [candidate]) == []
    assert calls == native.calls == []


@pytest.mark.parametrize("valid", [True, False])
def test_recorded_false_positive_repair_is_exact_scoped_and_idempotent(valid):
    store, product, _ = setup()
    row = seed(store, product, decision="CONFIRMED", reason="NATIVE_COMMUNITY_OVERLAP")
    row["audience_fit"].pop("status")
    row["audience_fit"]["terms"] = ["experience"]
    row["metadata"]["community_fit_terms"] = ["experience"]
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row)
    registry = TelegramCommunityRegistry(store)
    review = dict(
        product_id=str(product.id),
        product_revision_id=product_revision(vars(product)),
        audience_revision_id=audience_revision(store, product.id) if valid else "different",
        handle="testcommunity",
        prior_reason="NATIVE_COMMUNITY_OVERLAP",
        prior_terms=["experience"],
        decision="REJECTED",
        reason="PROJECT_REVIEW",
        review_source="ASSISTANT_REVIEW",
    )
    assert registry.apply_reviewed_corrections(product.id, reviews=[review]) == int(valid)
    assert registry.apply_reviewed_corrections(product.id, reviews=[review]) == 0
    saved = registry.list_for_product(product.id)[0]
    assert registry.hydrate_metadata(saved)["audience_decision"] == ("REJECTED" if valid else "UNKNOWN")


@pytest.mark.asyncio
async def test_parallel_workers_share_one_semantic_call():
    store, product, icps = setup()
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def judge(system, prompt):
        calls.append(prompt)
        started.set()
        await finish.wait()
        return AudienceFitJudgment(
            verdict="DIRECT", confidence=0.98, rationale="Matching audience", evidence=["BDSM"]
        )

    first = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    second = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    args = dict(
        product=product,
        icp=icps[0],
        handle="testcommunity",
        title="BDSM",
        metadata={
            "native_research_status": "VERIFIED",
            "about": "BDSM audience",
        },
    )
    task = asyncio.create_task(first.evaluate(**args))
    await started.wait()
    concurrent = await second.evaluate(**args)
    finish.set()
    result = await task
    cached = await second.evaluate(**args)
    assert concurrent["status"] == "EVALUATION_IN_PROGRESS"
    assert result["direct_fit"] is True
    assert cached["status"] == "CACHED"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_all_twelve_audience_segments_are_present_in_single_judgment():
    store, product, icps = setup()
    icps = [
        SimpleNamespace(title=f"Audience segment {i}", pain="Different shared interests") for i in range(12)
    ]
    store.put("icp_generation", str(product.id), {"icps": [vars(i) for i in icps]})
    seed(store, product)
    instance, _, calls = adapter(store, "DIRECT")
    await instance.refresh_registered(product, icps)
    assert len(calls) == 1
    assert all(f"Audience segment {i}" in calls[0] for i in range(12))


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [13, 20, 30])
async def test_wide_audience_keeps_every_segment_and_native_evidence_in_one_request(count):
    store, product, _ = setup()
    product.description = "Описание продукта " * 40
    product.problem_or_desire = "Задача покупателей " * 20
    product.known_audience = ["Основная аудитория " * 10] * 3
    icps = [
        SimpleNamespace(
            title=f"Руководители образовательных программ для взрослых, профиль S{i:02}",
            description="Подбирают программы повышения квалификации и преподавателей.",
        )
        for i in range(count)
    ]
    calls = []

    async def judge(_, prompt):
        calls.append(prompt)
        facts = json.loads(prompt)
        segments = facts["ideal_audience"]["segments"]
        assert len(segments) == count
        assert all(f"S{i:02}" in segment for i, segment in enumerate(segments))
        assert len(facts["telegram_community"]["example_messages"]) == 2
        assert "геодезисты" in facts["telegram_community"]["example_messages"][0]
        assert len(prompt) <= MAX_INPUT_CHARS
        return AudienceFitJudgment(verdict="DIRECT", confidence=0.99, rationale="Общая тема",
                                   evidence=["геодезисты"])

    model = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    metadata = {
        "native_research_status": "VERIFIED", "about": 'Программа "Геология" ' * 60,
        "recent_context": [{"text": "Образовательная встреча " * 50 + "геодезисты"},
                           {"text": "Геодезическая практика " * 50}],
    }
    args = dict(product=product, icp=audience_summary(icps), title="Семинары геологов " * 15,
                handle="geoseminars", metadata=metadata)
    result = await model.evaluate(**args)
    assert result["direct_fit"] and result["audience_segments_evaluated"] == count
    assert (await model.evaluate(**args))["status"] == "CACHED"
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("new_verdict", ["DIRECT", "UNRELATED"])
async def test_legacy_rejection_without_full_segment_coverage_is_reassessed_once(monkeypatch, new_verdict):
    store, product, _ = setup()
    icps = [SimpleNamespace(title=f"Segment {i}", pain="Community") for i in range(12)]
    icps.append(SimpleNamespace(title="Blockchain recruiters", pain="Web3 hiring"))
    store.put("icp_generation", str(product.id), {"icps": [vars(i) for i in icps]})
    seed(store, product)
    instance, native, calls = adapter(store)

    def legacy_summary(rows):
        summary = audience_summary(rows)
        summary.audience_profiles = summary.legacy_audience_profiles
        return summary

    with monkeypatch.context() as legacy:
        legacy.setattr("app.community_first_telegram_adapter.audience_summary", legacy_summary)
        await instance.refresh_registered(product, icps)
    registry = TelegramCommunityRegistry(store)
    row = registry.list_for_product(product.id)[0]
    assert row["audience_fit"]["status"] == "REJECTED"
    row["metadata"]["semantic_audience_fit"].pop("audience_segments_evaluated")
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row)
    key = f"{product.id}:entity:42"
    cached = store.get(AUDIENCE_FIT_CACHE_NAMESPACE, key)
    cached.pop("audience_segments_evaluated")
    store.put(AUDIENCE_FIT_CACHE_NAMESPACE, key, cached)

    async def judge(_, prompt):
        calls.append(prompt)
        assert "Blockchain recruiters" in json.loads(prompt)["ideal_audience"]["segments"][-1]
        return AudienceFitJudgment(verdict=new_verdict, confidence=0.99, rationale="Reviewed full audience",
                                   evidence=["Web3 hiring"])

    instance._semantic_fit.judge = judge
    assert registry.hydrate_metadata(row)["audience_decision"] == "UNKNOWN"
    await instance.refresh_registered(product, icps)
    await instance.refresh_registered(product, icps)
    final = registry.hydrate_metadata(registry.list_for_product(product.id)[0])
    assert final["audience_decision"] == ("CONFIRMED" if new_verdict == "DIRECT" else "REJECTED")
    assert final["semantic_audience_fit"]["audience_segments_evaluated"] == 13
    assert len(calls) == 2
    assert native.calls.count(("context", ("testcommunity",))) == 2


@pytest.mark.asyncio
async def test_wide_audience_preserves_manual_rejection_and_confirmation():
    store, product, _ = setup()
    icps = [SimpleNamespace(title=f"Segment {i}", pain="Community") for i in range(15)]
    store.put("icp_generation", str(product.id), {"icps": [vars(i) for i in icps]})
    seed(store, product, handle="rejectedpeer", decision="REJECTED", reason="USER_REJECTED")
    seed(store, product, handle="matchedpeer", decision="CONFIRMED", reason="SEMANTIC_DIRECT_FIT")
    instance, native, calls = adapter(store)
    await instance.refresh_registered(product, icps)
    assert calls == []
    assert native.calls == [("latest", ("matchedpeer",))]


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "verdict"), [(20, "DIRECT"), (12, "UNRELATED")])
async def test_old_sufficient_terminal_cache_without_registry_is_reused(count, verdict):
    store, product, _ = setup()
    rows = [SimpleNamespace(title=f"Segment {i}", pain="Community") for i in range(count)]
    summary = audience_summary(rows)
    old_icp = SimpleNamespace(
        title=summary.title, pain=summary.pain, audience_revision_id=summary.audience_revision_id,
        audience_profiles=summary.legacy_audience_profiles,
    )
    instance, _, calls = adapter(store, verdict)
    model = instance._semantic_fit
    args = dict(product=product, title="Community", handle="testcommunity",
                metadata={"native_research_status": "VERIFIED", "about": "Web3 hiring"})
    assert (await model.evaluate(icp=old_icp, **args))["status"] == "EVALUATED"
    key = f"{product.id}:testcommunity"
    cached = store.get(AUDIENCE_FIT_CACHE_NAMESPACE, key)
    cached.pop("audience_segments_evaluated")
    store.put(AUDIENCE_FIT_CACHE_NAMESPACE, key, cached)
    assert (await model.evaluate(icp=summary, cache_only=True, **args))["status"] == "CACHED"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_audience_change_during_model_call_cannot_stamp_stale_decision_as_current():
    store, product, icps = setup()
    seed(store, product)
    instance, _, _ = adapter(store)

    async def judge(system, prompt):
        store.put("icp_generation", str(product.id), {"icps": [{"title": "Changed during call"}]})
        return AudienceFitJudgment(
            verdict="DIRECT", confidence=0.99, rationale="Old audience", evidence=["Web3 hiring"]
        )

    instance._semantic_fit = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    found = await instance.refresh_registered(product, icps)
    assert all(c.metadata.get("community_fit_pass") is False for c in found)
    row = TelegramCommunityRegistry(store).list_for_product(product.id)[0]
    assert row["audience_fit"]["status"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_read_failure_preserves_unknown_instead_of_rejecting_audience():
    store, product, icps = setup()
    seed(store, product)
    instance, native, calls = adapter(store)
    native.results = lambda handles: [
        TelegramKnownCommunityInspection(h, "RETRYABLE_FAILED") for h in handles
    ]
    await instance.refresh_registered(product, icps)
    assert calls == []
    row = TelegramCommunityRegistry(store).list_for_product(product.id)[0]
    assert row["audience_fit"]["status"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_excluded_native_search_hits_are_not_resolved_or_read(monkeypatch):
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.functions.contacts import SearchRequest
    from telethon.tl.types import Channel, ChatPhotoEmpty

    reads, resolutions = [], []
    channels = [
        Channel(id=i, title=name, username=name, photo=ChatPhotoEmpty(), date=None, megagroup=True)
        for i, name in [(42, "renamed_rejected"), (43, "allowed_peer"), (44, "rejected_peer")]
    ]

    class Client:
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def get_entity(self, peer):
            resolutions.append(peer)
            raise AssertionError("excluded handles must not be resolved")

        async def get_input_entity(self, entity):
            return entity

        async def get_messages(self, entity, **kwargs):
            reads.append(entity.id)
            return []

        async def __call__(self, request):
            if isinstance(request, SearchRequest):
                return SimpleNamespace(chats=channels)
            assert isinstance(request, GetFullChannelRequest)
            return SimpleNamespace()

    monkeypatch.setattr("telethon.TelegramClient", lambda *args, **kwargs: Client())
    monkeypatch.setattr("telethon.sessions.StringSession", lambda value: value)
    transport = TelethonTelegramResearchTransport(
        api_id=123, api_hash="synthetic", session_string="synthetic"
    )
    monkeypatch.setattr(
        transport, "_snapshot", lambda entity, *args, **kwargs: SimpleNamespace(entity_id=entity.id)
    )
    results = await transport.discover_public(
        "audience",
        ["rejected_peer"],
        result_limit=5,
        recent_message_limit=4,
        excluded_handles={"rejected_peer"},
        excluded_entity_ids={42},
    )
    assert [row.entity_id for row in results] == [43]
    assert reads == [43]
    assert resolutions == []


def test_alias_compaction_does_not_resurrect_an_older_confirmation():
    store, product, _ = setup()
    registry = TelegramCommunityRegistry(store)
    negative = seed(store, product, decision="REJECTED", handle="renamed_peer")
    positive = seed(store, product, decision="CONFIRMED", handle="old_peer")
    store.delete(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, negative["id"])
    negative["id"] = f"{product.id}:entity:42"
    negative["audience_fit"].update(decided_at="2026-11-25T01:00:00+00:00", terms=["Rejection evidence"])
    positive["audience_fit"]["decided_at"] = "2026-01-01T00:00:00+00:00"
    for row in (negative, positive):
        row["metadata"]["telegram_entity_id"] = 42
        store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row)
    saved = registry.upsert(
        product_id=product.id,
        canonical_key="telegram:42:community",
        title="Renamed",
        url="https://t.me/old_peer",
        kind="CHANNEL",
        metadata={"handle": "old_peer", "telegram_entity_id": 42},
    )
    assert saved["audience_fit"]["status"] == "REJECTED"
    assert saved["audience_fit"]["terms"] == ["Rejection evidence"]
    assert len(registry.list_for_product(product.id)) == 1


@pytest.mark.parametrize("verdict, confidence", [("DIRECT", 0.5), ("UNRELATED", 0.99)])
def test_inconsistent_cached_direct_flag_cannot_confirm_audience(verdict, confidence):
    metadata = {}
    CommunityFirstTelegramDiscoveryAdapter._apply_semantic_decision(
        metadata,
        {
            "status": "CACHED",
            "verdict": verdict,
            "confidence": confidence,
            "direct_fit": True,
        },
    )
    assert metadata["audience_decision"] == "UNKNOWN"
    assert metadata["community_fit_pass"] is False
