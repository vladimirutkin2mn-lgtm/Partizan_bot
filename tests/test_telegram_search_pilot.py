"""Provider-to-report path with a mocked HTTP transport."""
import asyncio
import json
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest

from tools import telegram_search_pilot as pilot
from tools import telegram_search_pilot_providers as providers


def snapshot(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({
        "as_of": "2026-12-31T00:00:00Z", "known": ["known_group"], "restricted": ["banned_group"],
    }))
    return pilot.registry_snapshot(path)


def test_normalization_and_novelty(tmp_path):
    urls = [
        "https://t.me/Known_group/10?private=secret", "https://telegram.me/s/Known_group/10",
        "https://t.me/new_group", "https://t.me/banned_group", "https://t.me/anotherbot",
        "https://t.me/+private", "https://t.me/share/url", "https://example.com/?q=https://t.me/danger",
        "https://t.me.evil.test/fake",
    ]
    result = pilot.classify(urls, snapshot(tmp_path))
    assert result["unique"] == 3 and result["new_unverified"] == ["new_group"]
    assert result["reasons"]["DUPLICATE"] == 1
    assert result["suitable_count"] is None
    assert "secret" not in str(result) and "private" not in str(result)
    assert pilot.classify(urls)["new_unverified"] is None


async def test_two_providers_same_inputs_durable_journals(tmp_path):
    snap = snapshot(tmp_path)
    calls = []
    urls = ["https://t.me/known_group", "https://t.me/new_group", "https://t.me/banned_group"]

    def respond(req):
        data = json.loads(req.content)
        provider = "serper" if req.url.host == "google.serper.dev" else "tavily"
        path = tmp_path / f"{pilot.PLAN}-{provider}.json"
        record = json.loads(path.read_text())["records"]
        claimed = [x for x in record if x["status"] == "UNKNOWN"]
        assert len(claimed) == 1 and claimed[0]["started_at"]
        calls.append((provider, data.get("q", data.get("query")), claimed[0]["language"]))
        if provider == "serper":
            return httpx.Response(200, json={"organic": [{"link": u} for u in urls], "credits": 1})
        return httpx.Response(200, json={"results": [{"url": u} for u in urls], "usage": {"credits": 1}})
    search = partial(providers.search, transport=httpx.MockTransport(respond))
    a = await pilot.run_provider("serper", "dummy-key-for-fixture", 20, tmp_path, snap, search=search)
    b = await pilot.run_provider("tavily", "dummy-key-for-fixture", 20, tmp_path, snap, search=search)
    for p in pilot.PROVIDERS:
        assert [(lang, q) for provider, q, lang in calls if provider == p] == list(pilot.QUERIES)
    for journal in (a, b):
        s = journal["summary"]
        assert s["complete"] and s["attempted"] == s["completed"] == 20
        assert s["confirmed_credits"] == 20
        assert s["new_unverified_observed"] == ["new_group"]
        assert s["returned_positions_observed"] == s["inspected_positions_observed"] == 60
        assert s["suitable_count"] is None
        assert "dummy-key" not in str(journal)
    compare = pilot.compare(a["summary"], b["summary"])
    assert compare["shared_observed"] == 3 and compare["shared_new_unverified"] == 1
    assert compare["only_first_observed"] == compare["only_second_observed"] == 0
    with pytest.raises(FileExistsError):
        await pilot.run_provider("serper", "different-key", 20, tmp_path, snap, search=search)
    assert len(calls) == 40


@pytest.mark.parametrize("status,credits", [
    ("BLOCKED", None), ("RATE_LIMITED", None), ("UNKNOWN", None), ("TIMEOUT", None),
    ("OK", None), ("OK", 2), ("INVALID_RESPONSE", 1),
])
async def test_stop_after_one_unknown_or_unexpected_cost(tmp_path, status, credits):
    mock = AsyncMock(return_value={
        "status": status, "credits": credits, "raw_count": 1, "urls": ["https://t.me/new_group"],
    })
    journal = await pilot.run_provider("serper", "testkey", 20, tmp_path, None, search=mock)
    assert mock.call_count == 1
    s = journal["summary"]
    assert not s["complete"] and s["not_run"] == 19 and s["suitable_count"] is None
    assert s["new_unverified_observed"] is None
    with pytest.raises(FileExistsError):
        await pilot.run_provider("serper", "testkey", 20, tmp_path, None, search=mock)
    assert mock.call_count == 1


async def test_cancelled_request_receipt_survives(tmp_path):
    async def interrupted(*args):
        raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await pilot.run_provider("tavily", "testkey", 20, tmp_path, None, search=interrupted)
    journal = json.loads((tmp_path / f"{pilot.PLAN}-tavily.json").read_text())
    assert journal["records"][0]["status"] == "UNKNOWN"
    assert journal["summary"]["confirmed_credits"] is None
    with pytest.raises(FileExistsError):
        await pilot.run_provider("tavily", "testkey", 20, tmp_path, None, search=AsyncMock())


@pytest.mark.parametrize("status,count,urls", [
    ("EMPTY", 1, []), ("OK", 11, ["https://t.me/new_group"]), ("INVALID_RESPONSE", 0, []),
])
def test_partial_or_invalid_never_empty(status, count, urls):
    row = pilot._result(pilot._row(0), {"status": status, "raw_count": count, "urls": urls}, None)
    assert row["status"] == "INVALID_RESPONSE" and row["raw_count"] is None


def test_returned_positions_are_distinct_from_inspected_positions():
    urls = ["https://t.me/new_group"] * 10
    row = pilot._result(pilot._row(0), {"status": "OK", "raw_count": 15, "urls": urls}, None)
    report = pilot.summarize("serper", [row, *[pilot._row(i) for i in range(1, 20)]], None)
    assert report["returned_positions_observed"] == 15
    assert report["inspected_positions_observed"] == 10
    assert not report["complete"] and report["unique_observed"] == 1


async def test_missing_credits_prevents_any_attempt(tmp_path):
    mock = AsyncMock()
    with pytest.raises(ValueError):
        await pilot.run_provider("serper", "testkey", 19, tmp_path, None, search=mock)
    mock.assert_not_called()
    assert not list(tmp_path.iterdir())
