"""Owner-only channel-to-bot correction. No live Telegram, model, or payment calls."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from test_product_card_revisions import seed

from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateUpsertRequest
from app.autonomy_service import GrowthMandateService
from app.customer_autopilot import CustomerAutopilotService
from app.customer_product_card import ProductCardService
from app.customer_product_rescan import HISTORY_NAMESPACE, PROJECT_NAMESPACE, PROPOSAL_NAMESPACE
from app.customer_project_schemas import CustomerProductCardConfirmRequest
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.product_revisions import product_revision, require_current_result
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry

LINK = "https://t.me/tutor_bot"
OLD = "https://t.me/+oldInvite"


def confirmation(draft, **changes):
    return CustomerProductCardConfirmRequest.model_validate({
        "scan_id": draft["scan_id"], "name": "New Tutor",
        "description": "A Telegram bot for studying mathematics.",
        "value_proposition": "Practice sets for algebra",
        "known_audience": "Adults studying algebra",
        "telegram_search_languages": ["en", "ru"],
        "telegram_bot_url": "@Tutor_Bot", **changes,
    })


@pytest.fixture
async def setup(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("A manual destination correction must not call the model or source reader")

    monkeypatch.setattr("app.customer_product_card.get_llm_provider", forbidden)
    monkeypatch.setattr("app.customer_product_card.read_public_product_source", forbidden)
    store = MemoryRuntimeStateStore()
    intake, pid, old = await seed(store)
    key, product_id = str(pid), str(old.id)
    project = {
        **store.get(PROJECT_NAMESPACE, key),
        "project_type": "TELEGRAM_COMMUNITY", "reference_url": OLD, "website_url": OLD,
        "product_link": OLD, "source_type": "TELEGRAM", "autopilot_pause_reason": "CUSTOMER",
        "channel_preferences": {"TELEGRAM": "AUTO", "INSTAGRAM": "OFF"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        "preview": {"understanding": {"product": "old channel"}, "free_opportunity": {"stale": True}},
    }
    store.put(PROJECT_NAMESPACE, key, project)
    store.put("growth_mandate", product_id, {"product_id": product_id, "status": "PAUSED"})
    store.put("customer_results_connection", product_id, {"asset_type": "website", "event_type": "SIGNUP"})
    store.put("customer_telegram_connection", key, {"status": "ACTIVE"})
    store.put("customer_product_original_sources", key, {"project_id": key, "product_link": OLD})
    row = store.get("product_intake", product_id)
    row = {**row, "reference_links": [OLD], "product": {**row["product"], "reference_links": [OLD]}}
    store.put("product_intake", product_id, row)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    return store, service, pid, product_id, draft, intake


async def test_correct_destination_preserves_pause_and_history_and_requires_new_research(setup, monkeypatch):
    store, service, pid, product_id, draft, intake = setup
    previous = deepcopy(store._payloads)
    assert service.current(pid, "owner")["can_correct_telegram_bot"]
    old = store.get("product_intake", product_id)["product"]
    result = await service.save(pid, "owner", confirmation(draft))
    assert result["facts_changed"] and result["product_revision_id"] != old["revision_id"]
    project = store.get(PROJECT_NAMESPACE, str(pid))
    assert project["reference_url"] == project["product_link"] == LINK
    assert project["website_url"] is None and project["source_type"] == "TELEGRAM"
    assert project["autopilot_pause_reason"] == "CUSTOMER"
    assert project["research_requires_refresh"] and project["research_state"] == "NOT_STARTED"
    assert project["voice_refresh_status"] == "REVIEW_REQUIRED" and "research" not in project
    assert project["preview"]["understanding"]["product"] == "New Tutor"
    assert project["preview"]["free_opportunity"] is None
    for field in ("goal", "budget_usd", "channel_preferences", "channel_publisher_modes"):
        assert project[field] == previous[PROJECT_NAMESPACE, str(pid)][field]
    for key in previous:
        if key[0] not in {PROJECT_NAMESPACE, "product_intake", PROPOSAL_NAMESPACE}:
            assert store.get(*key) == previous[key]
    updated = intake.get_product(old["id"])
    assert updated.product_type == "Telegram bot" and updated.name == "New Tutor"
    assert updated.telegram_bot_url == LINK and updated.reference_links == [LINK]
    assert store.get("product_intake", product_id)["reference_links"] == [LINK]
    assert updated.language is None and set(updated.telegram_search_languages) == {"en", "ru"}
    assert not updated.customer_hypotheses and not updated.use_cases and updated.usp is None
    assert updated.known_audience == ["Adults studying algebra"]
    assert updated.revision_id == product_revision(updated.model_dump(mode="json"))
    assert store.list_namespace(HISTORY_NAMESPACE)[0]["old_product"] == old
    assert not service.current(pid, "owner")["can_correct_telegram_bot"]
    with pytest.raises(KeyError, match="PRODUCT_DEPENDENCY_STALE"):
        require_current_result(store, product_id, old["revision_id"])
    marker = TelegramCommunityRegistry(store).hydrate_metadata({
        "product_id": product_id,
        "audience_fit": {"confirmed": True, "product_revision_id": old["revision_id"]},
    })
    assert marker["audience_decision"] == "UNKNOWN"
    monkeypatch.setattr("app.customer_autopilot.customer_funnel_service.get_project_payload",
                        lambda *_: project)
    overview = CustomerAutopilotService(store).overview(pid, "test")
    assert overview.autopilot_status == "PAUSED"
    with pytest.raises(ValueError, match="PRODUCT_DRAFT_NOT_CURRENT"):
        await service.save(pid, "owner", confirmation(draft))


@pytest.mark.parametrize("url", [
    "https://t.me/+invite", "https://t.me/tutor", "https://example.test/tutorbot",
    LINK + "?start=other", LINK + "#hash", LINK + "/1", "http://t.me/tutor_bot",
    "https://t.me@other.test/tutor_bot", "https://t.me/tutör_bot", "@tutor\n_bot", "tutorbot",
])
def test_unsafe_or_ambiguous_links_rejected(url):
    with pytest.raises(ValidationError):
        confirmation({"scan_id": uuid4()}, telegram_bot_url=url)


@pytest.mark.parametrize("changed", [
    {"autopilot_pause_reason": None}, {"project_type": "WEBSITE_PRODUCT"},
    {"reference_url": LINK}, {"archived_at": "2026-10-01"},
    {"product_link": None, "website_url": None, "reference_url": "https://example.com"},
    {"reference_url": LINK, "product_link": LINK, "website_url": None},
])
async def test_wrong_scope_or_ambiguous_source_is_unchanged(setup, changed):
    store, service, pid, _, _, _ = setup
    store.put(PROJECT_NAMESPACE, str(pid), {**store.get(PROJECT_NAMESPACE, str(pid)), **changed})
    draft = await service.draft(pid, "owner")
    before = deepcopy(store._payloads)
    assert not service.current(pid, "owner")["can_correct_telegram_bot"]
    with pytest.raises(ValueError, match="TELEGRAM_BOT_PROJECT_NOT_ELIGIBLE"):
        await service.save(pid, "owner", confirmation(draft, telegram_bot_url=LINK))
    assert store._payloads == before


async def test_missing_facts_wrong_owner_and_shared_product_do_not_trigger_analysis(setup):
    store, service, pid, _, draft, _ = setup
    with pytest.raises(PermissionError):
        await service.save(pid, "other", confirmation(draft))
    with pytest.raises(ValueError, match="TELEGRAM_BOT_EXPLICIT_FACTS_REQUIRED"):
        await service.save(pid, "owner", confirmation(draft, known_audience=None))
    other = str(uuid4())
    store.put(PROJECT_NAMESPACE, other, {**store.get(PROJECT_NAMESPACE, str(pid)), "id": other})
    with pytest.raises(ValueError, match="TELEGRAM_BOT_PROJECT_NOT_ELIGIBLE"):
        await service.save(pid, "owner", confirmation(draft))
    assert not store.list_namespace(HISTORY_NAMESPACE)


async def test_concurrent_resume_aborts_all_correction_writes(setup, monkeypatch):
    store, service, pid, product_id, draft, _ = setup
    previous = deepcopy(store._payloads)
    real = store.replace_snapshots

    def race(changes):
        store.put("growth_mandate", product_id, {"product_id": product_id, "status": "ACTIVE"})
        return real(changes)

    monkeypatch.setattr(store, "replace_snapshots", race)
    with pytest.raises(ValueError, match="PRODUCT_CHANGED_SINCE_REVIEW"):
        await service.save(pid, "owner", confirmation(draft))
    previous["growth_mandate", product_id]["status"] = "ACTIVE"
    assert store._payloads == previous


@pytest.mark.parametrize("stale", ["project", "product", "draft", "mandate"])
async def test_stale_or_misbound_correction_is_ignored(setup, stale):
    store, service, pid, product_id, draft, _ = setup
    namespace, key, change = {
        "project": (PROJECT_NAMESPACE, str(pid), {"budget_usd": 22}),
        "product": ("product_intake", product_id, {"brief": "Owner edited this in another tab."}),
        "draft": (PROPOSAL_NAMESPACE, str(pid), {"project_id": str(uuid4())}),
        "mandate": ("growth_mandate", product_id, {"status": "ACTIVE"}),
    }[stale]
    store.put(namespace, key, {**store.get(namespace, key), **change})
    previous = deepcopy(store._payloads)
    with pytest.raises(ValueError, match="CHANGED|NOT_ELIGIBLE"):
        await service.save(pid, "owner", confirmation(draft))
    assert store._payloads == previous


async def test_public_product_route_uses_explicit_facts_and_returns_link_and_history(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app import customer_project_routes

    store, _, pid, _, draft, _ = setup
    monkeypatch.setattr(customer_project_routes, "get_runtime_store", lambda: store)
    monkeypatch.setattr(customer_project_routes, "_require_account", lambda _: {"id": "owner"})
    app = FastAPI()
    app.include_router(customer_project_routes.router)
    client = TestClient(app)
    path = f"/customer/account/projects/{pid}/product"
    assert client.get(path).json()["can_correct_telegram_bot"]
    payload = confirmation(draft, telegram_bot_url=LINK).model_dump(mode="json")
    result = client.post(f"{path}/confirm", json=payload)
    assert result.status_code == 200, result.text
    current = client.get(path).json()
    assert current["product"]["telegram_bot_url"] == LINK
    assert current["pending"] is None
    assert current["dependent_research_status"] == "REFRESH_REQUIRED"
    changed = current["history"]["changes"][-1]
    assert {"telegram_bot_url", "telegram_search_languages"}.issubset(changed["changed_fields"])
    assert changed["after"]["telegram_bot_url"] == LINK
    assert OLD not in str(changed)
    assert client.post(f"{path}/confirm", json=payload).status_code == 409


@pytest.fixture
def resumable(setup, monkeypatch):
    store, card, pid, product_id, draft, intake = setup
    store.delete("growth_mandate", product_id)
    mandates = GrowthMandateService(store)
    mandates.upsert(UUID(product_id), GrowthMandateUpsertRequest(
        total_budget_cap=10, max_autonomous_spend_per_experiment=1, max_autonomous_spend_per_day=1,
        allowed_platforms=[DistributionPlatform.TELEGRAM], allowed_actions=[DistributionActionType.COMMENT],
    ))
    paused = mandates.set_status(UUID(product_id), GrowthMandateStatus.PAUSED)
    monkeypatch.setattr("app.customer_autopilot.growth_mandate_service", mandates)
    monkeypatch.setattr("app.customer_autopilot.product_intake_service", intake)
    monkeypatch.setattr("app.customer_autopilot.customer_funnel_service.get_project_payload",
                        lambda *_: store.get(PROJECT_NAMESPACE, str(pid)))
    monkeypatch.setattr("app.customer_autopilot.customer_channel_service.autonomous_platforms",
                        lambda _: [DistributionPlatform.TELEGRAM])
    monkeypatch.setattr("app.customer_autopilot.distribution_analytics_service.product_analytics",
                        lambda _: SimpleNamespace(total_spend=0))
    autopilot = CustomerAutopilotService(store)
    monkeypatch.setattr(autopilot, "overview", lambda *_: None)
    monkeypatch.setattr(autopilot, "_materialize_staged_meta", lambda *_: None)

    def correct():
        asyncio.run(card.save(pid, "owner", confirmation(draft)))

    return autopilot, mandates, paused, correct


@pytest.mark.parametrize("at_commit", [False, True])
def test_correction_wins_against_stale_resume(setup, resumable, monkeypatch, at_commit):
    store, _, pid, product_id, _, _ = setup
    autopilot, mandates, paused, correct = resumable
    if at_commit:
        replace = store.replace_snapshots

        def race(changes):
            monkeypatch.setattr(store, "replace_snapshots", replace)
            correct()
            return replace(changes)

        monkeypatch.setattr(store, "replace_snapshots", race)
    else:
        summary = autopilot._balance.summary

        def race(*args):
            correct()
            return summary(*args)

        monkeypatch.setattr(autopilot._balance, "summary", race)
    with pytest.raises(ValueError, match="resume"):
        autopilot.set_status(pid, "test", "ACTIVE")
    project = store.get(PROJECT_NAMESPACE, str(pid))
    assert project["research_state"] == "NOT_STARTED" and project["autopilot_pause_reason"] == "CUSTOMER"
    assert project["product_link"] == project["reference_url"] == LINK
    assert project["product_revision_id"] == store.get("product_intake", product_id)["product"]["revision_id"]
    assert mandates.get(UUID(product_id)) == paused
    assert len(store.list_namespace(HISTORY_NAMESPACE)) == 1


def test_resume_wins_before_correction(setup, resumable):
    store, _, pid, product_id, _, _ = setup
    autopilot, mandates, paused, correct = resumable
    autopilot.set_status(pid, "test", "ACTIVE")
    with pytest.raises(ValueError, match="PROJECT_CHANGED_SINCE_REVIEW"):
        correct()
    active = mandates.get(UUID(product_id))
    assert active.status == "ACTIVE" and active.version == paused.version + 1
    project = store.get(PROJECT_NAMESPACE, str(pid))
    assert project["reference_url"] == OLD and project["autopilot_pause_reason"] is None
    assert not store.list_namespace(HISTORY_NAMESPACE)


def test_late_pause_cannot_restore_ready_channel(setup, resumable):
    store, _, pid, _, _, _ = setup
    autopilot, _, _, correct = resumable
    previous = store.get(PROJECT_NAMESPACE, str(pid))
    correct()
    with pytest.raises(RuntimeError, match="project changed"):
        autopilot._persist({**previous, "autopilot_pause_reason": "FUNDING"}, previous)
    assert store.get(PROJECT_NAMESPACE, str(pid))["product_link"] == LINK


def test_concurrent_revocation_wins_even_when_project_row_is_unchanged(setup, resumable, monkeypatch):
    store, _, pid, product_id, _, _ = setup
    autopilot, mandates, _, _ = resumable
    original = store.get(PROJECT_NAMESPACE, str(pid))
    replace = store.replace_snapshots

    def revoke(changes):
        mandates.set_status(UUID(product_id), GrowthMandateStatus.REVOKED)
        return replace(changes)

    monkeypatch.setattr(store, "replace_snapshots", revoke)
    with pytest.raises(ValueError, match="resume failed safely"):
        autopilot.set_status(pid, "test", "ACTIVE")
    assert store.get(PROJECT_NAMESPACE, str(pid)) == original
    assert mandates.get(UUID(product_id)).status == "REVOKED"
