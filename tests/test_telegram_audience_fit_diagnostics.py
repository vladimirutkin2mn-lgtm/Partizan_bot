from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from openai import APITimeoutError, RateLimitError

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_semantic_fit import (
    AUDIENCE_FIT_BUDGET_NAMESPACE,
    AUDIENCE_FIT_CACHE_NAMESPACE,
    AUDIENCE_FIT_DIAGNOSTIC_NAMESPACE,
    TelegramAudienceSemanticFit,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,category,retryable,http_status",
    [
        ("timeout", "TIMEOUT", True, None),
        ("rate_limit", "RATE_LIMIT", True, 429),
        ("invalid", "INVALID_STRUCTURED_OUTPUT", False, None),
        ("unknown", "UNKNOWN_ERROR", None, None),
    ],
)
async def test_safe_failure_retained_without_verdict_or_budget_bypass(kind, category, retryable, http_status):
    secret = "PRIVATE-POST-AND-KEY"
    request = httpx.Request("POST", "https://example.test/" + secret)

    async def judge(*_):
        if kind == "timeout":
            raise APITimeoutError(request=request)
        if kind == "rate_limit":
            raise RateLimitError(secret, response=httpx.Response(429, request=request), body={"key": secret})
        if kind == "invalid":
            return {"verdict": secret}
        raise RuntimeError(secret)

    store = MemoryRuntimeStateStore()
    fit = TelegramAudienceSemanticFit(store, enabled=True, judge=judge, daily_max=1)
    product = SimpleNamespace(id=uuid4(), name="test", description="test", known_audience=[])
    args = dict(
        product=product,
        icp=SimpleNamespace(title="audience", pain="test"),
        handle="test_peer",
        title="Community",
        metadata={"native_research_status": "VERIFIED", "about": secret},
    )
    result = await fit.evaluate(**args)
    assert result["status"] == "PROVIDER_ERROR"
    assert (result["error_category"], result["retryable"], result["http_status"]) == (
        category,
        retryable,
        http_status,
    )
    assert secret not in str(result)
    rows = store.list_namespace(AUDIENCE_FIT_DIAGNOSTIC_NAMESPACE)
    assert len(rows) == 1 and secret not in str(rows)
    assert rows[0]["product_id"] == str(product.id)
    assert rows[0]["error_phase"] == ("VALIDATE_VERDICT" if kind == "invalid" else "PROVIDER_CALL")
    assert store.list_namespace(AUDIENCE_FIT_CACHE_NAMESPACE) == []
    assert len(store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)) == 1
    repeated = await fit.evaluate(**args)
    assert repeated["status"] == "PROVIDER_ERROR" and repeated["cache_hit"] is True
    assert len(store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)) == 1


@pytest.mark.asyncio
async def test_recovery_replaces_last_failure_and_reserves_new_call():
    calls = 0

    async def judge(*_):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("private")
        return dict(
            verdict="UNRELATED", confidence=0.95, rationale="Different audience", evidence=["Native title"]
        )

    store = MemoryRuntimeStateStore()
    fit = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    product = SimpleNamespace(id=uuid4(), name="test", description="test", known_audience=[])
    args = dict(
        product=product,
        icp=SimpleNamespace(title="audience", pain="test"),
        handle="test_peer",
        title="Native title",
        metadata={"native_research_status": "VERIFIED"},
    )
    now = datetime.now(UTC)
    await fit.evaluate(**args, now=now)
    after_backoff = now + timedelta(minutes=15)
    assert (await fit.evaluate(**args, now=after_backoff))["rejected_fit"] is True
    row = store.list_namespace(AUDIENCE_FIT_DIAGNOSTIC_NAMESPACE)[0]
    assert row["status"] == "EVALUATED" and "error_category" not in row
    assert len(store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)) == 2
    assert (await fit.evaluate(**args, now=after_backoff))["status"] == "CACHED"
    assert calls == 2
