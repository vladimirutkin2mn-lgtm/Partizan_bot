"""Exercise the real SDK over a mock HTTP transport, including truncated JSON."""

import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import openai
import pytest

from app.config import get_settings
from app.openai_usage import capture_openai_usage_rows
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_semantic_fit import (
    AUDIENCE_FIT_BUDGET_NAMESPACE,
    AUDIENCE_FIT_CACHE_NAMESPACE,
    AUDIENCE_FIT_DIAGNOSTIC_NAMESPACE,
    MAX_OUTPUT_TOKENS,
    TelegramAudienceSemanticFit,
)

SECRET = "SECRET-RAW-COMMUNITY-REFUSAL"
GOOD = dict(verdict="UNRELATED", confidence=0.95, rationale="Different topic", evidence=["Native title"])


def response(kind):
    text = json.dumps(GOOD)
    if kind == "truncated":
        text = '{"verdict":"UNRELATED","rationale":"' + SECRET
    if kind == "invalid":
        text = json.dumps({"verdict": SECRET})
    if kind == "too_long":
        text = json.dumps({**GOOD, "rationale": SECRET * 50})
    part = {"type": "output_text", "text": text, "annotations": []}
    if kind == "refusal":
        part = {"type": "refusal", "refusal": SECRET}
    return dict(
        id="resp_mock",
        created_at=1,
        model="gpt-6-luna",
        object="response",
        status="incomplete"
        if kind in {"truncated", "incomplete_valid"}
        else "failed"
        if kind == "failed"
        else "completed",
        incomplete_details={"reason": "max_output_tokens"}
        if kind in {"truncated", "incomplete_valid"}
        else None,
        error={"code": "server_error", "message": SECRET} if kind == "failed" else None,
        output=[]
        if kind == "empty"
        else [dict(type="message", id="msg_mock", role="assistant", status="completed", content=[part])],
        usage=dict(
            input_tokens=100,
            output_tokens=400,
            total_tokens=500,
            input_tokens_details={"cached_tokens": 0},
            output_tokens_details={"reasoning_tokens": 350},
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,category",
    [
        ("truncated", "OUTPUT_LIMIT"),
        ("incomplete_valid", "OUTPUT_LIMIT"),
        ("empty", "MISSING_STRUCTURED_OUTPUT"),
        ("refusal", "MODEL_REFUSAL"),
        ("invalid", "INVALID_STRUCTURED_OUTPUT"),
        ("too_long", "INVALID_STRUCTURED_OUTPUT"),
        ("failed", "RESPONSE_NOT_COMPLETED"),
        ("ok", None),
        ("http_error", "HTTP_ERROR"),
    ],
)
@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-4.1-mini"])
async def test_real_sdk_envelope_validation_usage_and_single_reserved_request(
    monkeypatch, caplog, kind, category, model
):
    calls, clients, options = [], [], []
    original = openai.OpenAI

    def handle(req):
        calls.append(json.loads(req.content))
        return (
            httpx.Response(500, json={"error": {"message": SECRET}})
            if kind == "http_error"
            else httpx.Response(200, json=response(kind))
        )

    def make_client(**kw):
        options.append(kw)
        c = original(**kw, http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        clients.append(c)
        return c

    monkeypatch.setattr(openai, "OpenAI", make_client)
    monkeypatch.setattr(get_settings(), "openai_api_key", "test-key")
    store = MemoryRuntimeStateStore()
    fit = TelegramAudienceSemanticFit(store, enabled=True, daily_max=1, model=model)
    args = dict(
        product=SimpleNamespace(id=uuid4(), name="test", description="test", known_audience=[]),
        icp=SimpleNamespace(title="audience", pain="test"),
        handle="native_peer",
        title="Native title",
        metadata={"native_research_status": "VERIFIED", "about": "Different topic"},
    )
    try:
        usage = []
        with capture_openai_usage_rows(usage, task="audit", product_id=args["product"].id):
            result = await fit.evaluate(**args)
        assert len(calls) == 1 and options[0]["max_retries"] == 0
        request = calls[0]
        assert request["model"] == model
        assert request.get("reasoning") == ({"effort": "low"} if model == "gpt-6-luna" else None)
        assert len(usage) == (0 if kind == "http_error" else 1)
        if usage:
            assert usage[0]["output_tokens"] == 400
        assert request["max_output_tokens"] == MAX_OUTPUT_TOKENS
        assert request["text"]["format"]["strict"] is True
        assert request["text"]["format"]["schema"]["additionalProperties"] is False
        assert len(store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)) == 1
        diagnostic = store.list_namespace(AUDIENCE_FIT_DIAGNOSTIC_NAMESPACE)[0]
        assert SECRET not in str(diagnostic) + str(result) + caplog.text
        if category:
            assert result["status"] == "PROVIDER_ERROR" and result["error_category"] == category
            assert store.list_namespace(AUDIENCE_FIT_CACHE_NAMESPACE) == []
            repeated = await fit.evaluate(**args)
            assert repeated["cache_hit"] and repeated["error_category"] == category
            assert len(store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)) == 1
            if kind != "http_error":
                assert result["output_tokens"] == 400 and result["reasoning_tokens"] == 350
        else:
            assert result["status"] == "EVALUATED" and result["rejected_fit"] is True
            assert result["output_tokens"] == 400 and result["input_tokens"] == 100
            assert (await fit.evaluate(**args))["status"] == "CACHED"
        assert len(calls) == 1
    finally:
        for c in clients:
            c.close()
