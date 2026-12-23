import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.config import Settings
from app.openai_usage import (
    capture_audience_usage,
    log_openai_usage,
    openai_usage_context,
)

TASK = "icp_generation"


@pytest.fixture(autouse=True)
def price_book(monkeypatch):
    settings = Settings(_env_file=None, workspace_llm_cost_tariffs_json=json.dumps({
        "version": "synthetic-rate-card",
        "models": {"actual-model": {"default": {
            "input_per_million": "2", "cached_input_per_million": "1", "output_per_million": "8",
            "cache_write_30m_per_million": "3", "cache_write_12h_per_million": "4",
            "web_search_per_call": "0.01",
        }}},
    }))
    monkeypatch.setattr("app.openai_usage.get_settings", lambda: settings)
    return settings


def _response(**overrides):
    return SimpleNamespace(**{
        "id": "private-id", "model": "actual-model", "service_tier": "default",
        "output": [SimpleNamespace(type="web_search_call")],
        "usage": SimpleNamespace(
            input_tokens=2000, output_tokens=500,
            input_tokens_details=SimpleNamespace(
                cached_tokens=500, cache_write_tokens=1000,
                cache_write_tokens_details={"ttl_30m_tokens": 200, "ttl_12h_tokens": 800},
            ),
            output_tokens_details=SimpleNamespace(reasoning_tokens=200),
        ),
        **overrides,
    })


def _log(response):
    log_openai_usage(
        response, options={"model": "requested-alias", "reasoning": {"effort": "low"}},
        duration_seconds=0.48,
    )


def test_capture_observes_only_one_product_and_task_without_mutating_other_consumers(monkeypatch):
    product = uuid4()
    ledger = []
    monkeypatch.setattr("app.workspace_llm_costs.record_openai_response", lambda *a, **kw: ledger.append(kw))
    ordinary = []
    with capture_audience_usage(TASK, product) as calls:
        with openai_usage_context("preview_scan", product):
            _log(_response(id="unrelated"))
        with openai_usage_context(TASK, uuid4()):
            _log(_response(id="unrelated"))
        with openai_usage_context(TASK, product, collector=ordinary, run_id="private-run"):
            _log(_response())
            _log(_response())
            _log(_response(id=None))
    with openai_usage_context(TASK, product):
        _log(_response(id="outside"))
    assert len(ordinary) == 3 and ordinary[0]["response_id"] == "private-id"
    assert "estimated_cost_usd" not in ordinary[0]
    assert not ledger
    # 500 regular + 500 cached + 200 short writes + 800 long writes + 500 output + one search.
    assert calls == [{
        "model": "actual-model", "reasoning_effort": "low",
        "input_tokens": 2000, "cached_input_tokens": 500, "output_tokens": 500,
        "reasoning_tokens": 200, "duration_ms": 480, "web_search_calls": 1,
        "estimated_cost_usd": "0.0193", "pricing_version": "synthetic-rate-card",
    }]


@pytest.mark.parametrize("missing", ["model", "tier", "usage", "writes", "output", "tariff", "tool"])
def test_incomplete_evidence_never_reports_zero_cost(missing, price_book):
    response = _response()
    if missing == "model":
        response.model = None
    if missing == "tier":
        response.service_tier = "other"
    if missing == "usage":
        response.usage = None
    if missing == "writes":
        response.usage.input_tokens_details.cache_write_tokens = None
    if missing == "output":
        response.output = None
    if missing == "tariff":
        price_book.workspace_llm_cost_tariffs_json = ""
    if missing == "tool":
        response.output = [SimpleNamespace(type="image_generation_call")]
    with openai_usage_context(TASK, "p"), capture_audience_usage(TASK, "p") as calls:
        _log(response)
    [call] = calls
    assert call["model"] == response.model
    assert call["estimated_cost_usd"] is call["pricing_version"] is None
    if missing == "usage":
        assert call["input_tokens"] is call["output_tokens"] is call["reasoning_tokens"] is None
    if missing == "output":
        assert call["web_search_calls"] is None


async def test_parallel_requests_for_same_product_remain_separate_and_late_tasks_do_not_reopen_capture():
    async def capture(tokens):
        with capture_audience_usage(TASK, "p") as calls, openai_usage_context(TASK, "p"):
            await asyncio.sleep(0)
            response = _response(output=[])
            response.usage.output_tokens = tokens
            _log(response)
            late = asyncio.create_task(emit_late())
        await late
        return calls

    async def emit_late():
        _log(_response(id="late"))

    first, second = await asyncio.gather(capture(501), capture(503))
    assert [c["output_tokens"] for c in first + second] == [501, 503]
    assert first[0]["web_search_calls"] == 0
    assert Decimal(second[0]["estimated_cost_usd"]) - Decimal(first[0]["estimated_cost_usd"]) == Decimal(
        "0.000016"
    )
