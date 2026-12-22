"""No-network paid Telegram discovery budget and usage-ledger tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.config import Settings
from app.openai_usage import (
    capture_openai_usage_rows,
    log_openai_usage,
    openai_usage_context,
    openai_usage_step_context,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_paid_discovery_budget import (
    TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE,
    TELEGRAM_PAID_DISCOVERY_DENIAL_NAMESPACE,
    TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE,
    _PaidTelegramDiscoveryBudgetProvider,
)


class FakePaid:
    def __init__(self, fail=False):
        self.calls: list[str] = []
        self.fail = fail

    async def search(self, discovery_query, limit=5):
        await asyncio.sleep(0)
        self.calls.append(discovery_query.query)
        if self.fail:
            raise RuntimeError("unknown provider billing")
        return []


def _q(query="site:t.me FemDom groups"):
    return SimpleNamespace(query=query)


def _provider(store, delegate, project, at, monthly="0.35", envelope="0.20", *, pilot=None):
    return _PaidTelegramDiscoveryBudgetProvider(
        delegate, store, project,
        monthly_budget_usd=monthly,
        query_reservation_usd=envelope,
        pilot_project_id=pilot,
        now=lambda: at,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "valid", "empty", "invalid", "whitespace", "product_instead_of_project", "other_product",
    "unknown", "duplicate", "bad_mapping", "paused", "disconnected", "revoked", "expired",
])
async def test_project_restriction_is_checked_before_reservation(monkeypatch, case):
    from test_autonomous_opportunity_refresh import _mandate

    store, delegate, project = MemoryRuntimeStateStore(), FakePaid(), str(uuid4())
    at = datetime.now(UTC)
    mandate = _mandate().model_dump(mode="json")
    product = mandate["product_id"]
    value = {
        "empty": "", "invalid": "invalid-project", "whitespace": " ",
        "product_instead_of_project": product, "unknown": str(uuid4()),
    }.get(case, project)
    monkeypatch.setenv("TELEGRAM_PAID_DISCOVERY_PROJECT_ID", value)
    monkeypatch.delenv("TELEGRAM_PAID_DISCOVERY_ENABLED", raising=False)
    settings = Settings(_env_file=None)
    assert not settings.telegram_paid_discovery_enabled
    assert "telegram_paid_discovery_project_id" not in settings.model_dump()
    provider = _provider(store, delegate, product, at, pilot=settings.telegram_paid_discovery_project_id)
    # No account check at construction time can substitute for the current grant.
    assert provider.select_query([_q().query]) == _q().query
    if case == "expired":
        mandate["effective_until"] = at.isoformat()
    store.put("growth_mandate", product, mandate)
    store.put("customer_telegram_connection", project, {
        "status": "DISCONNECTED" if case == "disconnected" else "ACTIVE",
    })
    if case == "revoked":
        store.put("customer_telegram_automation_authorization", project, {"status": "REVOKED"})
    if case == "duplicate":
        other = str(uuid4())
        store.put("customer_acquisition_projects", other, {"id": other, "product_id": product})
    if case != "empty":
        store.put("customer_acquisition_projects", project, {
            "id": str(uuid4()) if case == "bad_mapping" else project,
            "product_id": str(uuid4()) if case == "other_product" else product,
            "channel_preferences": {"TELEGRAM": "AUTO"},
            "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
            "status": "PAUSED" if case == "paused" else "ACTIVE",
        })
    await provider.search(_q())
    allowed = case in {"valid", "empty"}
    expected = "COMPLETED_BILLING_UNKNOWN" if allowed else "PAID_PROJECT_NOT_ALLOWED"
    assert provider.last_paid_status == expected
    assert len(delegate.calls) == int(allowed)
    for namespace in (
        TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE,
    ):
        assert len(store.list_namespace(namespace)) == int(allowed)
    if not allowed:
        [denial] = store.list_namespace(TELEGRAM_PAID_DISCOVERY_DENIAL_NAMESPACE)
        assert denial["status"] == "PAID_PROJECT_NOT_ALLOWED"
        assert project not in str(denial)


@pytest.mark.asyncio
async def test_missing_price_envelope_blocks_all_calls_before_daily_claim():
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(), uuid4()
    for monthly, envelope in [(None, None), ("1", None), (None, "0.2"), ("0", "0.1")]:
        provider = _provider(
            store, delegate, product, datetime(2026, 10, 18, tzinfo=UTC),
            monthly, envelope,
        )
        assert await provider.search(_q()) == []
        assert provider.last_paid_status == "COST_ENVELOPE_NOT_CONFIGURED"
    assert delegate.calls == []
    assert store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE) == []
    denial = store.list_namespace(TELEGRAM_PAID_DISCOVERY_DENIAL_NAMESPACE)
    assert len(denial) == 1
    assert denial[0]["actual_billed_cost_usd"] is None


@pytest.mark.asyncio
async def test_one_atomic_daily_claim_survives_parallel_queries_and_restart():
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(), uuid4()
    at = datetime(2026, 10, 18, 9, tzinfo=UTC)
    a = _provider(store, delegate, product, at, monthly="2", envelope="0.25")
    b = _provider(store, delegate, product, at, monthly="2", envelope="0.25")
    assert await asyncio.gather(a.search(_q("site:t.me FemDom")), b.search(_q())) == [[], []]
    assert len(delegate.calls) == 1
    assert await _provider(store, delegate, product, at).search(_q()) == []
    assert len(delegate.calls) == 1
    rows = store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)
    assert rows[0]["maximum_paid_queries"] == 1
    assert rows[0]["status"] == "COMPLETED_BILLING_UNKNOWN"
    assert rows[0]["estimated_cost_reservation_usd"] == "0.25"
    assert rows[0]["usage_status"] == "NOT_REPORTED"
    assert rows[0]["actual_billed_cost_usd"] is None
    assert len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)) == 1


@pytest.mark.asyncio
async def test_monthly_envelope_stops_next_day_without_paid_provider_call():
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(), uuid4()
    at = datetime(2026, 10, 18, tzinfo=UTC)
    first = _provider(store, delegate, product, at)
    second = _provider(store, delegate, product, at + timedelta(days=1))
    assert await first.search(_q()) == []
    assert await second.search(_q()) == []
    assert second.last_paid_status == "MONTHLY_BUDGET_EXHAUSTED"
    assert len(delegate.calls) == 1
    claims = store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)
    assert {row["status"] for row in claims} == {
        "COMPLETED_BILLING_UNKNOWN", "MONTHLY_BUDGET_EXHAUSTED"
    }
    assert len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)) == 1
    assert store.list_namespace(TELEGRAM_PAID_DISCOVERY_DENIAL_NAMESPACE)[0][
        "status"
    ] == "MONTHLY_BUDGET_EXHAUSTED"


@pytest.mark.asyncio
async def test_provider_error_keeps_reservation_and_unknown_actual_charge():
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(fail=True), uuid4()
    at = datetime(2026, 10, 18, tzinfo=UTC)
    provider = _provider(store, delegate, product, at)
    with pytest.raises(RuntimeError, match="unknown provider billing"):
        await provider.search(_q())
    assert (await _provider(store, delegate, product, at).search(_q())) == []
    assert len(delegate.calls) == 1
    row = store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)[0]
    assert row["status"] == "PROVIDER_FAILED_CHARGE_UNKNOWN"
    assert row["actual_billed_cost_usd"] is None


@pytest.mark.asyncio
async def test_other_platform_queries_do_not_consume_telegram_budget():
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(), uuid4()
    at = datetime(2026, 10, 18, tzinfo=UTC)
    provider = _provider(store, delegate, product, at, None, None, pilot="invalid-project")
    assert await provider.search(_q("site:reddit.com founders")) == []
    assert len(delegate.calls) == 1
    assert store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE) == []


@pytest.mark.asyncio
async def test_other_products_have_independent_monthly_envelope():
    store, delegate = MemoryRuntimeStateStore(), FakePaid()
    at = datetime(2026, 10, 18, tzinfo=UTC)
    for product in [uuid4(), uuid4()]:
        assert await _provider(store, delegate, product, at).search(_q()) == []
    assert len(delegate.calls) == 2
    assert len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)) == 2


@pytest.mark.asyncio
async def test_monthly_slots_are_atomic_across_days_and_reset_next_month():
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(), uuid4()
    a = datetime(2026, 10, 18, tzinfo=UTC)
    b = datetime(2026, 10, 19, tzinfo=UTC)
    results = await asyncio.gather(
        _provider(store, delegate, product, a).search(_q("site:t.me first")),
        _provider(store, delegate, product, b).search(_q("site:t.me second")),
    )
    assert results == [[], []]
    assert len(delegate.calls) == 1
    assert await _provider(
        store, delegate, product, datetime(2026, 11, 1, tzinfo=UTC)
    ).search(_q()) == []
    assert len(delegate.calls) == 2
    assert len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "new_limit", "allowed"), [
    ("0.80", "0.25", "1", False),
    ("0.80", "0.20", "1", True),
    ("0.10", "0.90", "1", True),
    ("0.80", "0.25", "1.05", True),
    ("0.80", "0.10", "0.85", False),
    ("0.80", "0.20000000000000000000000000001", "1", False),
])
async def test_restart_preserves_each_historical_estimate(first, second, new_limit, allowed):
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(fail=True), uuid4()
    day = datetime(2026, 10, 30, tzinfo=UTC)
    with pytest.raises(RuntimeError):
        await _provider(store, delegate, product, day, "1", first).search(_q())
    delegate.fail = False
    provider = _provider(store, delegate, product, day + timedelta(days=1), new_limit, second)
    await provider.search(_q())
    assert provider.last_paid_status == (
        "COMPLETED_BILLING_UNKNOWN" if allowed else "MONTHLY_BUDGET_EXHAUSTED"
    )
    slots = store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)
    assert [row["reserved_usd"] for row in slots] == ([first, second] if allowed else [first])
    assert len(delegate.calls) == len(slots)
    # A new UTC month has its own reservation sequence.
    await _provider(store, delegate, product, day + timedelta(days=2), new_limit, second).search(_q())
    assert len(delegate.calls) == len(slots) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, "NaN", "0", "-1", "unknown"])
async def test_unreadable_monthly_reservation_blocks_new_query(invalid):
    store, delegate, product = MemoryRuntimeStateStore(), FakePaid(), uuid4()
    day = datetime(2026, 10, 12, tzinfo=UTC)
    key = f"{product}:2026-10:00"
    store.put(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE, key, {
        "id": key, "product_id": str(product), "reserved_usd": invalid,
    })
    await _provider(store, delegate, product, day, "1", "0.1").search(_q())
    assert not delegate.calls
    assert len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("second", "allowed_count"), [("0.25", 1), ("0.20", 2)])
async def test_losing_a_monthly_insert_counts_the_winning_workers_estimate(second, allowed_count):
    # Across UTC midnight both workers can own valid daily claims before either
    # has inserted the first monthly reservation. Force this interleaving.
    first_slot = Barrier(2)

    class RacingStore(MemoryRuntimeStateStore):
        def put_if_absent(self, namespace, entity_key, payload):
            if namespace == TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE and entity_key.endswith(":00"):
                first_slot.wait(timeout=5)
            return super().put_if_absent(namespace, entity_key, payload)

    store, delegate, product = RacingStore(), FakePaid(), uuid4()
    day = datetime(2026, 10, 13, tzinfo=UTC)

    def run(at, estimate):
        asyncio.run(_provider(store, delegate, product, at, "1.00", estimate).search(_q()))

    await asyncio.gather(
        asyncio.to_thread(run, day - timedelta(seconds=1), "0.80"),
        asyncio.to_thread(run, day, second),
    )
    assert len(delegate.calls) == allowed_count
    assert len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE)) == allowed_count


def test_usage_capture_preserves_parent_trace_and_correlation():
    parent_rows = []
    child_rows = []
    with openai_usage_context("discovery_trace", "project-123", run_id="run-123", collector=parent_rows):
        with openai_usage_step_context(step_id="step-1", query_id="query-1"):
            with capture_openai_usage_rows(
                child_rows, task="telegram_paid_discovery", product_id="project-123"
            ):
                response = SimpleNamespace(
                    id="response-1",
                    usage=SimpleNamespace(
                        input_tokens=16,
                        input_tokens_details=SimpleNamespace(cached_tokens=4),
                        output_tokens=8,
                        output_tokens_details=SimpleNamespace(reasoning_tokens=3),
                    ),
                    output=[SimpleNamespace(type="web_search_call")],
                )
                log_openai_usage(
                    response, options={"model": "mock"}, duration_seconds=0.1
                )
    assert len(parent_rows) == len(child_rows) == 1
    assert parent_rows[0] == child_rows[0]
    assert child_rows[0]["run_id"] == "run-123"
    assert child_rows[0]["step_id"] == "step-1"
    assert child_rows[0]["query_id"] == "query-1"
    assert child_rows[0]["web_search_calls"] == 1
    assert child_rows[0]["input_tokens"] == 16
