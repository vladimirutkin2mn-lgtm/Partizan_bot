"""Only description-only edits with matching, versioned evidence can retain a positive audience fit."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_product_card_revisions import Provider, confirmation, facts, seed

from app.customer_product_card import ProductCardService
from app.customer_product_rescan import HISTORY_NAMESPACE, PROJECT_NAMESPACE
from app.icp_agent import ICPEngine
from app.icp_service import ICP_NAMESPACE, InMemoryICPService
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ProductProfileView
from app.telegram_audience_decisions import audience_revision
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)
from app.telegram_fit_reuse import carry_forward_confirmations, validated_audience_revision

REGISTRY = TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
MANUAL = "USER_MANUALLY_CONFIRMED"


@pytest.fixture
async def edited(monkeypatch):
    store = MemoryRuntimeStateStore()
    intake, pid, old = await seed(store)
    key = str(old.id)
    generated = ICPEngine(None)._fallback_generation(old.model_dump(mode="json"))
    for i, candidate in enumerate(generated.candidates):
        candidate.title = f"Developers practising exercise {i}"
        candidate.rationale = ["Practising Python with personal feedback"]
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: Provider(generated))
    ranking = (await InMemoryICPService(store).generate(old)).model_dump(mode="json")
    scope = audience_revision(store, key)
    assert validated_audience_revision(key, old.revision_id, ranking) == scope
    registry = TelegramCommunityRegistry(store)
    for i, decision, reason in [
        (1, "CONFIRMED", MANUAL),
        (2, "CONFIRMED", "SEMANTIC_DIRECT_FIT"),
        (3, "REJECTED", "SEMANTIC_UNRELATED"),
        (4, "UNKNOWN", "SEMANTIC_INSUFFICIENT"),
        (5, "CONFIRMED", "NATIVE_COMMUNITY_OVERLAP"),
    ]:
        registry.review(
            product_id=old.id, canonical_key=f"telegram:{i}:community", title="Python practice",
            url=f"https://t.me/python{i}", kind="CHANNEL" if i == 2 else "GROUP",
            decision=decision, reason=reason, metadata={
                "handle": f"python{i}", "telegram_entity_id": i, "native_research_status": "VERIFIED",
                "product_revision_id": old.revision_id, "access_state": "NO_ACCESS",
                "actionability": "RESEARCH_ONLY", "source_checked_at": datetime.now(UTC).isoformat(),
                "community_fit_terms": ["Python practice"],
                "semantic_audience_fit": {
                    "verdict": "DIRECT", "confidence": 0.95, "prompt_version": "audience-interest-v3",
                    "audience_segments_evaluated": ranking["ranked_count"], "evidence": ["Python practice"],
                } if i == 2 else {},
            },
        )
    changed = facts().model_copy(update={"description": "An AI tutor for developers learning Python."})
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: Provider(changed))
    card = ProductCardService(store)
    draft = await card.draft(pid, "owner")
    assert draft["impact"] == {
        "segments": ranking["ranked_count"], "communities": 5, "confirmed_communities": 3,
        "preview_found": False, "research_ready": True, "active_telegram": False,
    }
    await card.save(pid, "owner", confirmation(draft, changed))
    history_id = f"{pid}:{draft['scan_id']}"
    history = store.get(HISTORY_NAMESPACE, history_id)
    assert history["changed_fields"] == ["description"]
    assert history["previous_audience_revision_id"] == scope
    current = intake.get_product(old.id)
    assert current.revision_id != old.revision_id
    fresh = deepcopy(ranking)
    fresh["product_revision_id"] = current.revision_id
    fresh["icps"].reverse()
    for segment in fresh["icps"]:
        segment["id"] = str(uuid4())
    store.put(ICP_NAMESPACE, key, fresh)
    return store, key, history_id


async def test_fresh_ranking_automatically_reuses_evidence_on_the_card_path(edited):
    store, key, history_id = edited
    history = store.get(HISTORY_NAMESPACE, history_id)
    current = ProductProfileView.model_validate(history["new_product"])
    # Restore the previous revision marker to exercise the real service regeneration path.
    ranking = store.get(ICP_NAMESPACE, key)
    store.put(ICP_NAMESPACE, key, {**ranking, "product_revision_id": history["old_product"]["revision_id"]})
    ranking = await InMemoryICPService(store).get_or_generate(current)
    assert ranking.product_revision_id == current.revision_id
    registry = TelegramCommunityRegistry(store)
    confirmations = [
        row for row in registry.list_for_product(key) if registry.hydrate_metadata(row)["registry_confirmed"]
    ]
    assert len(confirmations) == 2
    assert all(row["native_snapshot"]["access_state"] == "NO_ACCESS" for row in confirmations)


async def test_only_proven_fit_is_rebound_without_changing_evidence_or_access(edited):
    store, key, history_id = edited
    registry = TelegramCommunityRegistry(store)
    before = deepcopy(registry.list_for_product(key))
    assert all(not registry.hydrate_metadata(row)["registry_confirmed"] for row in before)
    assert carry_forward_confirmations(store, key) == 2
    assert carry_forward_confirmations(store, key) == 0
    history = store.get(HISTORY_NAMESPACE, history_id)
    after = registry.list_for_product(key)
    for i in (0, 1):
        expected_fit = {
            **before[i]["audience_fit"],
            "product_revision_id": history["new_product"]["revision_id"],
            "carried_from_product_revision_id": history["old_product"]["revision_id"],
            "carried_by_scan_id": history["scan_id"],
        }
        assert after[i] == {**before[i], "audience_fit": expected_fit}
        hydrated = registry.hydrate_metadata(after[i])
        assert hydrated["registry_confirmed"]
        assert hydrated["access_state"] == "NO_ACCESS" and hydrated["actionability"] == "RESEARCH_ONLY"
    assert after[2:] == before[2:]


@pytest.mark.parametrize(("field", "changed"), [
    ("known_audience", ["Other audience"]), ("telegram_search_languages", ["ru"]),
    ("constraints", ["No public replies"]), ("name", "Other brand"), ("language", "German"),
    ("market", "DE"), ("reference_links", ["https://t.me/another_bot"]), ("allowed_channels", ["Web"]),
    ("description", "New location https://t.me/new_bot"),
    ("telegram_bot_url", "https://t.me/another_bot"),
])
async def test_raw_card_change_is_checked_even_if_changed_fields_incomplete(edited, field, changed):
    store, key, history_id = edited
    history = deepcopy(store.get(HISTORY_NAMESPACE, history_id))
    profile = history["new_product"]
    profile[field] = changed
    revision = profile["revision_id"] = product_revision(profile)
    store.put(HISTORY_NAMESPACE, history_id, history)
    store.put("product_intake", key, {**store.get("product_intake", key), "product": profile})
    for ns, row_key in ((ICP_NAMESPACE, key), (PROJECT_NAMESPACE, history["project_id"])):
        store.put(ns, row_key, {**store.get(ns, row_key), "product_revision_id": revision})
    assert carry_forward_confirmations(store, key) == 0


@pytest.mark.parametrize("missing", [
    "history", "scope", "owner", "old_card", "card_version", "ranking_version", "foreign_ranking",
    "changed_lowest_segment", "local_fallback", "partial_segments", "stale_segment", "duplicate_segment",
])
async def test_incomplete_or_mismatched_history_or_ranking_cannot_restore_anything(edited, missing):
    store, key, history_id = edited
    history = deepcopy(store.get(HISTORY_NAMESPACE, history_id))
    ranking = deepcopy(store.get(ICP_NAMESPACE, key))
    segment = ranking["icps"][0]
    if missing == "history":
        history = {}
    elif missing == "scope":
        history.pop("previous_audience_revision_id")
    elif missing == "owner":
        history["changed_by"] = "another-owner"
    elif missing == "old_card":
        history["old_product"]["known_audience"] = []
    elif missing == "card_version":
        history["old_product"].pop("revision_id")
    elif missing == "ranking_version":
        ranking.pop("product_revision_id")
    elif missing == "foreign_ranking":
        ranking["product_id"] = str(uuid4())
    elif missing == "changed_lowest_segment":
        segment["trigger"] = "Different purchase trigger"
    elif missing == "local_fallback":
        segment["rationale"] = ["Deterministic local fallback for contract testing."]
    elif missing == "partial_segments":
        ranking["icps"].pop()
    elif missing == "stale_segment":
        segment["product_id"] = str(uuid4())
    elif missing == "duplicate_segment":
        ranking["icps"].append({**segment, "id": str(uuid4())})
        ranking["ranked_count"] += 1
        ranking["generated_count"] += 1
    store.put(HISTORY_NAMESPACE, history_id, history)
    store.put(ICP_NAMESPACE, key, ranking)
    before = deepcopy(store.list_namespace(REGISTRY))
    assert carry_forward_confirmations(store, key) == 0
    assert store.list_namespace(REGISTRY) == before


@pytest.mark.parametrize("issue", [
    "weak", "incomplete", "unverified", "handle_reassigned", "unversioned", "wrong_scope", "late",
])
async def test_bad_or_late_record_is_left_alone(edited, issue):
    store, key, _ = edited
    row_id = f"{key}:entity:2"
    row = deepcopy(store.get(REGISTRY, row_id))
    fit = row["audience_fit"]
    if issue == "weak":
        row["metadata"]["semantic_audience_fit"]["confidence"] = 0.84
    elif issue == "incomplete":
        row["metadata"]["semantic_audience_fit"]["audience_segments_evaluated"] -= 1
    elif issue == "unverified":
        row["native_snapshot"]["native_research_status"] = "UNKNOWN"
    elif issue == "handle_reassigned":
        store.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{key}:handle:python2", {"registry_id": "another"})
    elif issue == "unversioned":
        fit.pop("product_revision_id")
    elif issue == "wrong_scope":
        fit["audience_revision_id"] = "another"
    elif issue == "late":
        fit["decided_at"] = fit["confirmed_at"] = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    store.put(REGISTRY, row_id, row)
    assert carry_forward_confirmations(store, key) == 1
    assert store.get(REGISTRY, row_id) == row


@pytest.mark.parametrize("race", [
    PROJECT_NAMESPACE, HISTORY_NAMESPACE, "product_intake", ICP_NAMESPACE, REGISTRY,
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
])
async def test_race_cancels_entire_batch(edited, race, monkeypatch):
    store, key, _ = edited
    before = deepcopy(store.list_namespace(REGISTRY))
    replace = store.replace_snapshots

    def conflict(changes):
        ns, row_id, original, _ = next(change for change in changes if change[0] == race)
        replacement = {**original, "changed_by": "another"}
        if race == REGISTRY:
            replacement["audience_fit"] = {"status": "REJECTED", "confirmed": False}
            before[0] = replacement
        store.put(ns, row_id, replacement)
        return replace(changes)

    monkeypatch.setattr(store, "replace_snapshots", conflict)
    assert carry_forward_confirmations(store, key) == 0
    assert store.list_namespace(REGISTRY) == before
