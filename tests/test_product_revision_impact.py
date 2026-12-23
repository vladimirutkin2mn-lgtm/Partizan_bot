"""Read-only preview and shared ranking across separate web and worker instances."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_product_card_revisions import Provider, confirmation, facts, seed

from app.audience_intelligence_service import AUDIENCE_MAP_NAMESPACE, InMemoryAudienceIntelligenceService
from app.customer_product_card import ProductCardService
from app.customer_product_rescan import HISTORY_NAMESPACE, PROJECT_NAMESPACE, PROPOSAL_NAMESPACE
from app.icp_agent import ICPEngine
from app.icp_service import ICP_NAMESPACE, InMemoryICPService
from app.product_revision_impact import product_change_impact
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE


async def test_impact_is_a_snapshot_without_generation_or_mutation(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, pid, old = await seed(store)
    key = str(old.id)
    project = store.get(PROJECT_NAMESPACE, str(pid))
    assert product_change_impact(store, project, {}) is None
    assert product_change_impact(store, project, {"status": "DRAFT"}) is None
    project["preview"] = {"free_opportunity": {"title": "A saved preview"}}
    store.put(PROJECT_NAMESPACE, str(pid), project)
    service = ProductCardService(store)
    for i in range(3):
        store.put(
            TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
            str(i),
            {
                "id": str(i),
                "product_id": key if i < 2 else str(uuid4()),
                "metadata": {
                    "community_fit_pass": True,
                    "product_revision_id": old.revision_id if i else "stale",
                },
            },
        )
    before = deepcopy(store._payloads)
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: pytest.fail("unexpected model"))
    draft = await service.draft(pid, "owner")
    assert draft["impact"] == {
        "segments": 0,
        "communities": 2,
        "confirmed_communities": 1,
        "active_telegram": False,
        "research_ready": True,
        "preview_found": True,
    }
    assert service.current(pid, "owner")["pending"]["impact"] == draft["impact"]
    assert store._payloads == {**before, (PROPOSAL_NAMESPACE, str(pid)): draft}
    with pytest.raises(PermissionError):
        await service.draft(pid, "another")
    other = str(uuid4())
    store.put(PROJECT_NAMESPACE, other, {**project, "id": other, "customer_account_id": "another"})
    hidden = (await service.draft(pid, "owner"))["impact"]
    assert hidden["segments"] is hidden["communities"] is hidden["confirmed_communities"] is None
    assert not any(hidden.values())


async def test_legacy_counts_are_visible_but_cannot_authorize_reuse(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, pid, old = await seed(store)
    key = str(old.id)
    ranking = (await InMemoryICPService(store).generate(old)).model_dump(mode="json")
    ranking.pop("product_revision_id")
    store.put(ICP_NAMESPACE, key, ranking)
    intake = deepcopy(store.get("product_intake", key))
    intake["product"].pop("revision_id")
    store.put("product_intake", key, intake)
    card = ProductCardService(store)
    draft = await card.draft(pid, "owner")
    assert draft["impact"]["segments"] == len(ranking["icps"])
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: Provider(facts("SalesCoach")))
    await card.save(pid, "owner", confirmation(draft, facts("SalesCoach")))
    history = store.get(HISTORY_NAMESPACE, f"{pid}:{draft['scan_id']}")
    assert not history.get("previous_audience_revision_id")
    assert (await card.draft(pid, "owner"))["impact"]["segments"] == 0


async def test_one_provider_call_during_concurrent_request_and_no_cached_map(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, _, old = await seed(store)
    key = str(old.id)
    started, finish = asyncio.Event(), asyncio.Event()

    class SlowProvider(Provider):
        async def parse(self, **kwargs):
            started.set()
            await finish.wait()
            return await super().parse(**kwargs)

    provider = SlowProvider(ICPEngine(None)._fallback_generation(old.model_dump(mode="json")))
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: provider)
    web, worker = InMemoryICPService(store), InMemoryICPService(store)
    task = asyncio.create_task(web.get_or_generate(old))
    await asyncio.wait_for(started.wait(), timeout=2)
    with pytest.raises(ValueError, match="IN_PROGRESS"):
        await worker.get_or_generate(old)
    finish.set()
    assert await task == await worker.get_or_generate(old)
    assert len(provider.calls) == 1
    mapping = dict(
        product_id=key,
        product_revision_id=old.revision_id,
        top_icp_count=1,
        opportunity_count=0,
    )
    browser = InMemoryAudienceIntelligenceService(store)
    store.put(AUDIENCE_MAP_NAMESPACE, key, mapping)
    assert browser.get(old.id).top_icp_count == 1
    store.put(AUDIENCE_MAP_NAMESPACE, key, {**mapping, "top_icp_count": 3})
    assert browser.get(old.id).top_icp_count == 3
    store.put(AUDIENCE_MAP_NAMESPACE, key, {**mapping, "product_id": str(uuid4())})
    with pytest.raises(KeyError):
        browser.get(old.id)


async def test_parallel_ranking_write_wins_even_on_same_product_revision(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, _, old = await seed(store)
    key = str(old.id)
    service = InMemoryICPService(store)
    initial = (await service.generate(old)).model_dump(mode="json")

    class RacingProvider(Provider):
        async def parse(self, **kwargs):
            store.put(ICP_NAMESPACE, key, {**initial, "generation_diagnostics": {"source": "MODEL"}})
            return await super().parse(**kwargs)

    provider = RacingProvider(ICPEngine(None)._fallback_generation(old.model_dump(mode="json")))
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: provider)
    with pytest.raises(ValueError, match="CHANGED_DURING_ANALYSIS"):
        await service.generate(old)
    assert store.get(ICP_NAMESPACE, key)["generation_diagnostics"] == {"source": "MODEL"}


@pytest.mark.parametrize("offline", [True, False])
async def test_provider_failure_cannot_replace_a_confirmed_card_or_its_audience(monkeypatch, offline):
    store = MemoryRuntimeStateStore()
    intake, pid, old = await seed(store)
    key = str(old.id)
    service = InMemoryICPService(store)
    await service.generate(old)
    card = ProductCardService(store)
    draft = await card.draft(pid, "owner")
    before = deepcopy(store._payloads)

    class FailedProvider:
        async def parse(self, **kwargs):
            raise RuntimeError("confidential provider failure")

    monkeypatch.setattr(
        "app.llm.get_settings", lambda: SimpleNamespace(app_env="production", llm_provider="mock")
    )
    monkeypatch.setattr(
        "app.customer_product_card.get_llm_provider", lambda: None if offline else FailedProvider()
    )
    with pytest.raises(ValueError, match="^PRODUCT_ANALYSIS_UNAVAILABLE$"):
        await card.draft(pid, "owner", analyze=True)
    changed = confirmation(draft, facts("SalesCoach"))
    with pytest.raises(ValueError, match="^PRODUCT_ANALYSIS_UNAVAILABLE$"):
        await card.save(pid, "owner", changed)
    assert store._payloads == before
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: Provider(facts("SalesCoach")))
    await card.save(pid, "owner", changed)
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: None if offline else FailedProvider())
    with pytest.raises(ValueError, match="^AUDIENCE_"):
        await service.get_or_generate(intake.get_product(old.id))
    assert store.get(ICP_NAMESPACE, key) == before[(ICP_NAMESPACE, key)]
    with pytest.raises(KeyError, match="STALE"):
        service.get(old.id)
