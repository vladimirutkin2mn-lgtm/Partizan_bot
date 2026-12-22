from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.autonomous_opportunity_refresh import AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE
from app.manual_opportunity_refresh import ManualOpportunityRefreshService
from app.runtime_store import MemoryRuntimeStateStore


@pytest.mark.asyncio
async def test_manual_output_omits_channel_window_without_mutating_completed_or_failed_refresh():
    saved = {"status": "REFRESHED", "telegram_channel_window": {"channels": {"private": "time"}}}
    failed = {"status": "FAILED", "last_completed_search": saved}
    worker = AsyncMock()
    worker.run_once.return_value = [saved, failed]
    service = ManualOpportunityRefreshService(store=MemoryRuntimeStateStore(), refresh_service=worker)
    assert await service.run_once(product_id=uuid4(), force=True) == [
        {"status": "REFRESHED"}, {"status": "FAILED", "last_completed_search": {"status": "REFRESHED"}},
    ]
    assert "telegram_channel_window" in saved and failed["last_completed_search"] is saved


class InspectingRefreshService:
    def __init__(self, store: MemoryRuntimeStateStore) -> None:
        self.store = store
        self.calls: list[dict] = []

    async def run_once(self, *, product_id, interval_seconds, force):
        marker = self.store.get(
            AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
            str(product_id),
        )
        self.calls.append(
            {
                "product_id": product_id,
                "interval_seconds": interval_seconds,
                "force": force,
                "marker": marker,
            }
        )
        return [{"product_id": str(product_id), "status": "REFRESHED"}]


class EmptyRefreshService:
    async def run_once(self, *, product_id, interval_seconds, force):
        return []


class InspectingManualRefreshService(ManualOpportunityRefreshService):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.direct_calls = []

    async def _run_direct_product_discovery(self, product_id):
        self.direct_calls.append(product_id)
        return {
            "product_id": str(product_id),
            "status": "REFRESHED",
            "mode": "MANUAL_DIRECT",
        }


@pytest.mark.asyncio
async def test_force_refresh_preserves_the_saved_outcome_and_passes_force_to_discovery() -> None:
    store = MemoryRuntimeStateStore()
    product_id = uuid4()
    previous = {
        "product_id": str(product_id),
        "status": "REFRESHED",
        "last_success_at": datetime.now(UTC).isoformat(),
        "opportunity_count": 7,
    }
    store.put(
        AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
        str(product_id),
        previous,
    )
    delegate = InspectingRefreshService(store)
    service = ManualOpportunityRefreshService(
        store=store,
        refresh_service=delegate,
    )

    result = await service.run_once(product_id=product_id, force=True)

    assert result[0]["status"] == "REFRESHED"
    assert len(delegate.calls) == 1
    assert delegate.calls[0]["force"] is True
    assert delegate.calls[0]["marker"] == previous


@pytest.mark.asyncio
async def test_non_force_refresh_keeps_existing_cadence_marker() -> None:
    store = MemoryRuntimeStateStore()
    product_id = uuid4()
    last_success_at = datetime.now(UTC).isoformat()
    store.put(
        AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
        str(product_id),
        {
            "product_id": str(product_id),
            "status": "REFRESHED",
            "last_success_at": last_success_at,
        },
    )
    delegate = InspectingRefreshService(store)
    service = ManualOpportunityRefreshService(
        store=store,
        refresh_service=delegate,
    )

    await service.run_once(product_id=product_id, force=False)

    assert delegate.calls[0]["force"] is False
    assert delegate.calls[0]["marker"]["last_success_at"] == last_success_at


@pytest.mark.asyncio
async def test_manual_refresh_falls_back_to_read_only_direct_discovery_without_mandate() -> None:
    store = MemoryRuntimeStateStore()
    product_id = uuid4()
    service = InspectingManualRefreshService(
        store=store,
        refresh_service=EmptyRefreshService(),
    )

    result = await service.run_once(product_id=product_id, force=True)

    assert result == [
        {
            "product_id": str(product_id),
            "status": "REFRESHED",
            "mode": "MANUAL_DIRECT",
        }
    ]
    assert service.direct_calls == [product_id]
