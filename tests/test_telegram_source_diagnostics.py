"""Check request, cooldown and owner-visible evidence together without making a network call."""

from datetime import UTC, datetime, timedelta

import pytest
from test_telegram_tgstat_catalog import FakeSource, PaidSpy, _icp, _product

from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_tgstat_catalog import TGStatCatalogError, TGStatCatalogExpansion, catalog_wait_evidence


def _stages(store, queue):
    reports = CustomerTelegramDiscoveryService(store)._public_stages(queue.snapshot())
    return {row.stage: row for row in reports}


@pytest.mark.parametrize(("code", "seconds", "status", "wait"), [
    (403, None, "BLOCKED", "PARTIZAN_24H"),
    (429, 42, "DEFERRED_RATE_LIMIT", "PARTIZAN_24H"),
    (429, 86400, "DEFERRED_RATE_LIMIT", "PARTIZAN_24H"),
    (503, 172800, "FAILED_RETRYABLE", "RETRY_AFTER"),
])
async def test_report_binds_http_failure_and_wait_to_each_pass(code, seconds, status, wait):
    product, store = _product(), MemoryRuntimeStateStore()
    source = FakeSource(TGStatCatalogError(f"TGSTAT_HTTP_{code}", seconds))
    at = datetime(2026, 12, 22, 12, tzinfo=UTC)
    paid = PaidSpy()
    catalog = TGStatCatalogExpansion(store, source=source, enabled=True)
    engine = CommunityFirstAudienceIntelligenceEngine(paid, store=store, catalog_expansion=catalog)

    async def attempt(when):
        queue = TelegramDiscoveryStageQueue(store, product.id, now=when)
        queue.mark("native", "DEFERRED_COOLDOWN", reason="NATIVE_QUERY_ALREADY_ATTEMPTED")
        result = await catalog.replenish(product, [_icp()], confirmed_count=0, now=when,
                                         surface_gaps=("CHANNEL",))
        engine._record_catalog_stage(queue, result)
        engine.last_paid_fallback_gate = "PAID_SEARCH_DISABLED"
        engine._record_paid_stage(queue, None)
        return queue

    first = await attempt(at)
    row = _stages(store, first)["catalog"]
    assert row.status == status and str(code) in row.detail and row.catalog_wait == wait
    assert row.next_attempt_at == at + timedelta(seconds=max(86400, seconds or 0))
    assert row.search_query.endswith(":channels")
    assert "also incomplete" in _stages(store, first)["paid"].detail
    deferred = await attempt(at + timedelta(hours=20))
    later = _stages(store, deferred)["catalog"]
    assert later.status == "DEFERRED_COOLDOWN" and later.search_query is None
    assert later.catalog_wait == wait and later.next_attempt_at == row.next_attempt_at
    assert str(code) in later.detail and "No new request" in later.detail
    assert len(source.calls) == 1 and paid.calls == 0
    source.failure = None
    newest = await attempt(row.next_attempt_at)
    success = _stages(store, newest)["catalog"]
    assert success.status == "STAGED_UNVERIFIED" and success.catalog_wait is None
    assert str(code) not in success.detail and "also incomplete" not in _stages(store, newest)["paid"].detail
    assert _stages(store, first)["catalog"] == row
    assert _stages(store, deferred)["catalog"] == later
    assert len(source.calls) == 2 and paid.calls == 0


def test_previous_catalog_error_cannot_be_inferred_from_legacy_or_malformed_evidence():
    product, store = _product(), MemoryRuntimeStateStore()
    queue = TelegramDiscoveryStageQueue(store, product.id)
    queue.mark("catalog", "DEFERRED_RATE_LIMIT", reason="SOURCE_THROTTLED")
    old = _stages(store, queue)["catalog"]
    assert "exact code was not recorded" in old.detail and old.catalog_wait is None
    queue.mark("catalog", "DEFERRED_COOLDOWN", reason="NOT_DUE",
               inspection={"catalog_wait": "opaque", "previous_catalog_response": "private-error"})
    assert "private-error" not in str(queue.snapshot())
    assert _stages(store, queue)["catalog"].catalog_wait is None
    queue.mark("paid", "BLOCKED", reason="PAID_PROJECT_NOT_ALLOWED",
               inspection={"catalog_wait": "RETRY_AFTER"})
    paid = _stages(store, queue)["paid"]
    assert paid.catalog_wait is None and "not authorized for this project" in paid.detail
    damaged = {"product_id": "A", "source": "TGSTAT_PUBLIC", "status": "TGSTAT_HTTP_403",
               "last_attempt_at": "2026-12-22T12:00:00+00:00",
               "local_next_attempt_at": "2026-12-23T12:00:00+00:00",
               "next_attempt_at": "2026-12-24T12:00:00+00:00"}
    assert not catalog_wait_evidence(damaged, "A", "NOT_DUE")
    assert not catalog_wait_evidence({**damaged, "provider_retry_at": damaged["next_attempt_at"]},
                                     "B", "NOT_DUE")
