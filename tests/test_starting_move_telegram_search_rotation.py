import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

import app.broad_research as research_module
from app.broad_research import BroadResearchService, PreviewResearchUnavailableError
from app.customer_starting_move import CustomerStartingMoveService, icp_service, product_intake_service
from app.runtime_store import MemoryRuntimeStateStore
from tests.test_selected_channel_scoped_research import StaticProvider, _hit, _icp_result, _product


@pytest.fixture
def workspace(monkeypatch):
    product = _product()
    segments = _icp_result()
    # Distinct ICP IDs can resolve to the same web search after whitespace/case normalization.
    for i, segment in enumerate(segments.icps):
        segment.title = ["Consultants", "  CONSULTANTS  ", "Payroll admins"][min(i, 2)]
    store = MemoryRuntimeStateStore()
    project = {
        "id": str(uuid4()), "product_id": str(product.id), "selected_acquisition_channel": "TELEGRAM",
    }
    store.put("product_intake", str(product.id), {"product": product.model_dump(mode="json")})
    store.put("customer_acquisition_projects", project["id"], project)
    monkeypatch.setattr(product_intake_service, "get_product", lambda _: product)
    monkeypatch.setattr(icp_service, "get", lambda _: segments)
    return store, project


@pytest.mark.asyncio
async def test_manual_retry_reaches_another_icp_without_repeating_the_query(workspace):
    store, project = workspace
    provider = StaticProvider([])
    service = CustomerStartingMoveService(store, BroadResearchService(store, provider))
    assert (await service.research(project)).state == "NEEDS_RESEARCH"

    provider.hits = [_hit("https://t.me/payroll_admins")]
    restarted = CustomerStartingMoveService(store, BroadResearchService(store, provider))
    result = await restarted.research(project)
    assert result.state == "READY"
    assert str(result.url) == "https://t.me/payroll_admins"
    assert await restarted.research(project) == result
    assert len(provider.queries) == 2
    assert provider.queries[0].query.startswith("Consultants ")
    assert provider.queries[1].query.startswith("Payroll admins ")


@pytest.mark.asyncio
async def test_exhaustion_waits_for_least_recent_query_and_another_project_can_search(workspace, monkeypatch):
    store, project = workspace
    provider = StaticProvider([])
    service = CustomerStartingMoveService(store, BroadResearchService(store, provider))
    now = datetime(2026, 12, 10, 9, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(research_module, "datetime", Clock)
    await service.research(project)
    now += timedelta(minutes=10)
    await service.research(project)
    delayed = await service.research(project)
    assert delayed.state == "NEEDS_RESEARCH"
    assert "2026-12-11 09:00:00 UTC" in delayed.recommended_action
    assert len(provider.queries) == 2

    other = {**project, "id": str(uuid4())}
    store.put("customer_acquisition_projects", other["id"], other)
    await service.research(other)
    assert provider.queries[-1] == provider.queries[0]
    now += timedelta(hours=24)
    await service.research(project)
    assert len(provider.queries) == 4
    assert provider.queries[-1] == provider.queries[0]


@pytest.mark.asyncio
async def test_product_revision_has_independent_attempts(workspace, monkeypatch):
    store, project = workspace
    provider = StaticProvider([])
    service = CustomerStartingMoveService(store, BroadResearchService(store, provider))
    initial = await service.research(project)
    revised = _product().model_copy(update={"market": "Canada"})
    store.put("product_intake", str(revised.id), {"product": revised.model_dump(mode="json")})
    monkeypatch.setattr(product_intake_service, "get_product", lambda _: revised)
    second = await service.research(project)
    assert initial.product_revision_id != second.product_revision_id
    assert len(provider.queries) == 2
    assert provider.queries[0] == provider.queries[1]


@pytest.mark.asyncio
async def test_concurrent_click_and_lost_provider_response_do_not_repeat_charge(workspace):
    store, project = workspace
    entered, finish = asyncio.Event(), asyncio.Event()

    class TimeoutProvider(StaticProvider):
        async def search(self, discovery_query, limit=3):
            self.queries.append(discovery_query)
            entered.set()
            await finish.wait()
            raise TimeoutError("Lost provider response")

    provider = TimeoutProvider([])
    service = CustomerStartingMoveService(store, BroadResearchService(store, provider))
    first = asyncio.create_task(service.research(project))
    await asyncio.wait_for(entered.wait(), timeout=2)
    try:
        with pytest.raises(ValueError, match="already in progress"):
            await service.research(project)
        assert len(provider.queries) == 1
    finally:
        finish.set()
        with pytest.raises(PreviewResearchUnavailableError):
            await first
    with pytest.raises(PreviewResearchUnavailableError):
        await service.research(project)
    assert provider.queries[1].query.startswith("Payroll admins ")
