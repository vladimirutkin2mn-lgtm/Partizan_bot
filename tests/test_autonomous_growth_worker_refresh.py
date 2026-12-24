from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.autonomous_growth_worker import AutonomousGrowthWorker
from app.runtime_store import MemoryRuntimeStateStore


class FakeRefreshService:
    def __init__(self) -> None:
        self.calls: list[tuple[object, int, bool, bool]] = []

    async def run_once(
        self, *, product_id=None, interval_seconds, prepare_group_memberships, prospect_telegram,
    ):
        self.calls.append((product_id, interval_seconds, prepare_group_memberships, prospect_telegram))
        return []


class FakeAsyncService:
    async def run_once(self, *, product_id=None):
        return SimpleNamespace()


class FakeSweepService:
    def __init__(self) -> None:
        self.store = MemoryRuntimeStateStore()
        self.calls = 0

    async def run_once(self, product_id=None):
        self.calls += 1
        return SimpleNamespace(model_dump_json=lambda: "{}")


def test_one_shot_worker_refreshes_opportunities_before_execution_sweep() -> None:
    refresh = FakeRefreshService()
    sweep = FakeSweepService()
    worker = AutonomousGrowthWorker(
        sweep_service=sweep,
        autoresearch_execution_service=FakeAsyncService(),
        autoresearch_loop_service=FakeAsyncService(),
        opportunity_refresh_service=refresh,
    )
    product_id = uuid4()

    result = worker.run(
        once=True,
        interval_seconds=300,
        discovery_interval_seconds=21600,
        product_id=product_id,
        emit=lambda _: None,
    )

    assert result == 0
    assert refresh.calls == [(product_id, 21600, False, False)]
    assert sweep.calls == 1


@pytest.mark.parametrize(("once", "scoped", "prepare_memberships"), [
    (True, False, False),
    (False, True, False),
    (False, False, True),
])
def test_only_the_unscoped_recurring_worker_can_prepare_memberships(
    monkeypatch, once, scoped, prepare_memberships,
):
    monkeypatch.setattr(
        "app.autonomous_growth_worker.customer_autopilot_service.reconcile_safety_policy",
        lambda **kwargs: None,
    )
    web = AsyncMock()
    monkeypatch.setattr("app.telegram_searxng.scheduled_searxng", web)
    refresh, sweep = FakeRefreshService(), FakeSweepService()
    sweep.store.ephemeral = once  # Represent the recurring worker's required durable store.
    worker = AutonomousGrowthWorker(
        sweep_service=sweep,
        autoresearch_execution_service=FakeAsyncService(),
        autoresearch_loop_service=FakeAsyncService(),
        opportunity_refresh_service=refresh,
    )
    product_id = uuid4() if scoped else None

    assert worker.run(
        once=once,
        interval_seconds=300,
        product_id=product_id,
        max_runs=1,
        emit=lambda _: None,
    ) == 0
    assert refresh.calls == [(product_id, 21600, prepare_memberships, prepare_memberships)]
    if prepare_memberships:
        web.assert_awaited_once_with(sweep.store)
    else:
        web.assert_not_awaited()
