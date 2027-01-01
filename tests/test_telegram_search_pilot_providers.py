"""Only simulated HTTP for the paid-provider pilot adapters."""

import json

import httpx
import pytest

from tools import telegram_search_pilot_providers as providers

QUERY = 'site:t.me/s/ "Books"'
KEY = "test-secret-key"


async def _call(provider, response, *, language="en", query=QUERY, key=KEY):
    calls = []

    async def respond(request):
        calls.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    result = await providers.search(
        provider, query, language, key, transport=httpx.MockTransport(respond),
    )
    assert set(result) == {"status", "urls", "raw_count", "http_status", "credits", "latency_ms"}
    assert type(result["latency_ms"]) is int and result["latency_ms"] >= 0
    assert KEY not in str(result)
    return result, calls


@pytest.mark.parametrize("language", ["en", "ru"])
@pytest.mark.parametrize("provider", ["serper", "tavily"])
async def test_single_request_fixed_endpoint_limits_and_language(provider, language):
    url = "https://t.me/sample_books/22?foo=1"
    if provider == "serper":
        rows = {"organic": [{"link": url, "title": "ignored"}], "credits": 1}
    else:
        rows = {"results": [{"url": url, "content": "ignored"}], "usage": {"credits": 1}}
    result, calls = await _call(provider, httpx.Response(200, json=rows), language=language)
    assert result == {
        **result, "status": "OK", "urls": [url], "raw_count": 1, "http_status": 200, "credits": 1,
    }
    assert len(calls) == 1
    request, = calls
    assert request.method == "POST"
    assert str(request.url) == (
        "https://google.serper.dev/search" if provider == "serper" else "https://api.tavily.com/search"
    )
    assert KEY not in str(request.url) and KEY.encode() not in request.content
    assert request.headers["accept-encoding"] == "identity"
    payload = json.loads(request.content)
    if provider == "serper":
        assert request.headers["x-api-key"] == KEY
        assert "authorization" not in request.headers
        assert payload == {"q": QUERY, "hl": language, "num": 10}
    else:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert "x-api-key" not in request.headers
        assert payload == {
            "query": QUERY,
            "language": language,
            "filter_by_language": False,
            "search_depth": "basic",
            "topic": "general",
            "max_results": 10,
            "auto_parameters": False,
            "include_answer": False,
            "include_images": False,
            "include_raw_content": False,
            "include_usage": True,
        }


@pytest.mark.parametrize("provider,row_key,url_key", [
    ("serper", "organic", "link"), ("tavily", "results", "url"),
])
async def test_rank_limit_retains_duplicates_and_raw_position_count(provider, row_key, url_key):
    urls = ["https://example.org/irrelevant", "https://t.me/sample_books"] * 6
    data = {row_key: [{url_key: url} for url in urls]}
    result, calls = await _call(provider, httpx.Response(200, json=data))
    assert len(calls) == 1
    assert result["status"] == "OK"
    assert result["urls"] == urls[:10]
    assert result["raw_count"] == 12
    assert result["credits"] is None


@pytest.mark.parametrize("provider,row_key", [
    ("serper", "organic"), ("tavily", "results"),
])
@pytest.mark.parametrize("other_fields,expected", [
    ({}, "EMPTY"),
    ({"error": "upstream refused"}, "INVALID_RESPONSE"),
    ({"detail": {"error": "provider failure"}}, "INVALID_RESPONSE"),
    ({"success": False}, "INVALID_RESPONSE"),
])
async def test_explicit_empty_is_distinguished_from_upstream_failure(
    provider, row_key, other_fields, expected,
):
    result, calls = await _call(provider, httpx.Response(200, json={row_key: [], **other_fields}))
    assert len(calls) == 1 and result["status"] == expected
    assert result["raw_count"] == (0 if expected == "EMPTY" else None)
    assert result["urls"] == [] and result["credits"] is None


@pytest.mark.parametrize("provider,row_key,url_key", [
    ("serper", "organic", "link"), ("tavily", "results", "url"),
])
@pytest.mark.parametrize("body_kind", ["omitted", "null", "not_list", "bad_row", "bad_url", "blank"])
async def test_invalid_result_shape_never_masquerades_as_empty(provider, row_key, url_key, body_kind):
    body = {
        "omitted": {},
        "null": {row_key: None},
        "not_list": {row_key: {}},
        "bad_row": {row_key: ["text"]},
        "bad_url": {row_key: [{url_key: 42}]},
        "blank": {row_key: [{url_key: ""}]},
    }[body_kind]
    result, calls = await _call(provider, httpx.Response(200, json=body))
    assert len(calls) == 1
    assert result["status"] == "INVALID_RESPONSE" and result["raw_count"] is None


@pytest.mark.parametrize("provider", ["serper", "tavily"])
@pytest.mark.parametrize("code,status", [
    (206, "INVALID_RESPONSE"), (302, "ERROR"), (400, "ERROR"), (401, "BLOCKED"),
    (402, "BLOCKED"), (403, "BLOCKED"), (408, "TIMEOUT"), (422, "ERROR"),
    (429, "RATE_LIMITED"), (432, "BLOCKED"), (433, "BLOCKED"), (434, "ERROR"),
    (500, "UNKNOWN"), (502, "UNKNOWN"), (504, "TIMEOUT"),
])
async def test_http_status_never_follows_redirect_or_retries(provider, code, status):
    result, calls = await _call(provider, httpx.Response(
        code, headers={"Location": "https://example.org/untrusted"},
        json={"organic": [], "results": [], "detail": KEY},
    ))
    assert len(calls) == 1
    assert result["status"] == status and result["http_status"] == code
    assert result["raw_count"] is None and result["credits"] is None


@pytest.mark.parametrize("provider", ["serper", "tavily"])
@pytest.mark.parametrize("error,status", [
    (httpx.ReadTimeout(KEY), "TIMEOUT"),
    (httpx.ConnectTimeout(KEY), "TIMEOUT"),
    (httpx.ReadError(KEY), "UNKNOWN"),
    (httpx.ConnectError(KEY), "UNKNOWN"),
    (httpx.RemoteProtocolError(KEY), "UNKNOWN"),
])
async def test_unknown_network_outcome_is_not_retried_or_leaked(provider, error, status):
    result, calls = await _call(provider, error)
    assert len(calls) == 1
    assert result["status"] == status and result["http_status"] is None
    assert result["raw_count"] is None and result["credits"] is None


@pytest.mark.parametrize("provider,row_key,url_key", [
    ("serper", "organic", "link"), ("tavily", "results", "url"),
])
@pytest.mark.parametrize("url", [
    f"https://example.org/{KEY}",
    "https://example.org/test%2Dsecret%2Dkey",
])
async def test_reflected_secret_is_not_returned(provider, row_key, url_key, url):
    data = {row_key: [{url_key: url}], "usage": {"credits": 1}, "credits": 1}
    result, calls = await _call(provider, httpx.Response(200, json=data))
    assert len(calls) == 1
    assert result["status"] == "INVALID_RESPONSE" and result["urls"] == []
    assert result["raw_count"] is None and result["credits"] == 1


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html>captcha</html>"),
    httpx.Response(200, content=b"not-json", headers={"Content-Type": "application/json"}),
    httpx.Response(200, json={"organic": []}, headers={"Content-Encoding": "unexpected"}),
    httpx.Response(200, json={"organic": []}, headers={"Content-Length": "5"}),
    httpx.Response(200, json={"organic": []}, headers={"Content-Length": "300000"}),
])
async def test_malformed_or_non_json_response_is_not_empty(response):
    result, calls = await _call("serper", response)
    assert len(calls) == 1
    assert result["status"] == "INVALID_RESPONSE" and result["raw_count"] is None


@pytest.mark.parametrize("value", [None, True, "1", 1.5, -1, 10001])
async def test_credit_receipt_is_not_inferred(value):
    result, calls = await _call("tavily", httpx.Response(
        200, json={"results": [], "usage": {"credits": value}},
    ))
    assert len(calls) == 1
    assert result["status"] == "EMPTY" and result["credits"] is None


@pytest.mark.parametrize("provider,language,query,key", [
    ("bogus", "en", QUERY, KEY),
    ("serper", "de", QUERY, KEY),
    ("serper", "en", "", KEY),
    ("serper", "en", QUERY, ""),
    ("tavily", "en", QUERY, KEY + "\n"),
    ("tavily", "en", QUERY + " " + KEY, KEY),
])
async def test_invalid_input_causes_zero_network_requests(provider, language, query, key):
    result, calls = await _call(
        provider, httpx.Response(200, json={}), language=language, query=query, key=key,
    )
    assert calls == []
    assert result["status"] == "ERROR" and result["http_status"] is None
    assert result["credits"] is None
