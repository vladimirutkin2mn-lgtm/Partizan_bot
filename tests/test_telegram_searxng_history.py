"""Real scheduling and the read-only customer view, with a synthetic HTTP transport."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from test_telegram_searxng import NOW, SIX, _active, _measure, _service

from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion
from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_history import ATTEMPTS, HISTORY, WINDOW
from app.telegram_searxng_limits import PROJECT_GAP, SLOT


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=True,
    ))
    return MemoryRuntimeStateStore()


def _view(store, project, at):
    return CustomerTelegramDiscoveryService(store).for_project(project, now=at)


def _page(*urls, errors=None):
    return httpx.Response(200, json={
        "results": [{"url": url, "content": "private_snippet"} for url in urls],
        "unresponsive_engines": errors or [], "query": "private_echo",
    })


def _worker(store, *responses):
    pages = iter(responses)
    calls = []

    def send(request):
        calls.append(parse_qs(request.content.decode()))
        return next(pages)

    transport = httpx.MockTransport(send)
    return SearxngExpansion(store, enabled=True, client=SearxngClient(transport)), calls


async def test_engine_error_survives_restart_and_empty_success_and_matches_sent_queries(store):
    product, project = _active(store)
    _measure(store, product, project, NOW, pending_groups=3)
    key = str(product.id)
    worker, first = _worker(store, _page(errors=[["duckduckgo", "CAPTCHA private_detail"]]))
    await worker.run_once(now=NOW)
    assert not (await worker.run_once(now=NOW + SLOT))
    worker, second = _worker(store, _page())
    at = NOW + PROJECT_GAP
    await worker.run_once(now=at)
    snapshot = deepcopy(store.get(HISTORY, key))
    assert "private_" not in str(snapshot) and "Books" not in str(store.get(SEARXNG_RUN, key))
    view = _view(store, project, at)
    latest, earlier = view.searxng_history
    assert (earlier["engine"], earlier["language"], earlier["query_kind"]) == ("duckduckgo", "ru", "CHANNEL")
    assert earlier["query"] == first[0]["q"][0] == 'site:t.me "Books" канал'
    assert earlier["status"] == "ENGINE_BLOCKED" and earlier["detail"] == "CAPTCHA"
    assert earlier["http_status"] == 200 and "service_retry_at" not in earlier
    assert earlier["engine_retry_at"] == (NOW + timedelta(hours=48)).isoformat()
    assert earlier["next_attempt_at"] == at.isoformat()
    assert set(earlier).isdisjoint({"rows", "result_count", "found_count", "reserved_count"})
    assert latest["query"] == second[0]["q"][0] == 'site:t.me/s/ "Readers"'
    assert latest["engine"] == "bing" and latest["status"] == "NO_PUBLIC_LINKS"
    assert latest["result_count"] == latest["found_count"] == latest["reserved_count"] == 0
    assert latest["rows"] == [] and latest["truncated"] is False
    assert view.last_searxng["status"] == latest["status"] and "query" not in view.last_searxng
    assert len(first) == len(second) == 1 and store.get(HISTORY, key) == snapshot
    assert _view(store, project, NOW).searxng_history == [earlier]


async def test_service_refusal_has_http_code_and_own_deadline_no_invented_results(store):
    product, project = _active(store)
    worker, calls = _worker(store, httpx.Response(429, headers={"Retry-After": "100000"}, text="secret"))
    await worker.run_once(now=NOW)
    entry, = _view(store, project, NOW).searxng_history
    assert entry["status"] == "RATE_LIMITED" and entry["http_status"] == 429
    assert entry["service_retry_at"] == (NOW + timedelta(seconds=100000)).isoformat()
    assert set(entry).isdisjoint({"engine_retry_at", "detail", "result_count", "rows", "reserved_count"})
    assert "secret" not in str(store.get(HISTORY, str(product.id)))
    assert len(calls) == 1


async def test_original_result_count_and_per_link_decisions_before_and_after_registry_checks(store):
    product, project = _active(store)
    _measure(store, product, project, NOW, pending_groups=3)
    key = str(product.id)
    registry = TelegramCommunityRegistry(store)
    registry.stage_public_handle_if_new(
        product_id=product.id, handle="known_club", title="Known", kind="CHANNEL", metadata={},
    )
    TelegramCommunityRestrictionMemory(store).remember(project, "blocked_club", reason="NO_WRITE_ACCESS")
    worker, calls = _worker(
        store, _page("https://t.me/already_saved"),
        _page("https://example.org/a?private_other", "https://t.me/+private_invite",
              "https://t.me/BooksBot", "https://t.me/share/url", "https://t.me/already_saved",
              "https://t.me/known_club", "https://t.me/blocked_club",
              "https://telegram.me/s/ReadersClub/51?secret=value", "https://t.me/readersclub/52#private"),
        _page("https://t.me/+private_invite", "https://example.org"),
    )
    for step in range(3):
        await worker.run_once(now=NOW + step * PROJECT_GAP)
    last, middle, first = _view(store, project, NOW + 2 * PROJECT_GAP).searxng_history
    assert last["result_count"] == 2 and last["found_count"] == 0
    assert last["rows"] == [{"rank": 1, "reason": "PRIVATE"}, {"rank": 2, "reason": "NOT_TELEGRAM"}]
    assert first["reserved_count"] == 1
    assert (middle["result_count"], middle["found_count"], middle["reserved_count"]) == (9, 4, 1)
    assert [row["reason"] for row in middle["rows"]] == [
        "NOT_TELEGRAM", "PRIVATE", "BOT", "SERVICE", "IN_RESERVE", "KNOWN", "RESTRICTED",
        "RESERVED", "DUPLICATE",
    ]
    assert middle["rows"][7] == {"rank": 8, "url": "https://t.me/s/readersclub/51", "reason": "RESERVED"}
    raw = str(store.get(HISTORY, key))
    assert all(token not in raw for token in ("private", "secret", "BooksBot", "example.org", "share/url"))
    assert len(registry.list_for_product(product.id)) == 1 and len(calls) == 3
    # A transfer from the reserve is neither another attempt nor a reason to rewrite old rows.
    at = NOW + 2 * PROJECT_GAP + timedelta(minutes=5)
    _measure(store, product, project, at, ready=2)
    await worker.run_once(now=at)
    assert len(registry.list_for_product(product.id)) == 2
    assert _view(store, project, at).searxng_history == [last, middle, first]
    assert len(calls) == 3


async def test_history_is_bounded_and_current_owner_only_even_on_pause(store):
    product, project = _active(store)
    key = str(product.id)
    worker, calls = _worker(store, *[_page() for _ in range(ATTEMPTS + 1)])
    for step in range(ATTEMPTS + 1):
        at = NOW + step * PROJECT_GAP
        if step * PROJECT_GAP % SIX == timedelta(0):
            _measure(store, product, project, at)
        await worker.run_once(now=at)
    assert len(calls) == ATTEMPTS + 1
    assert len(store.get(HISTORY, key)["attempts"]) == ATTEMPTS
    assert "query" not in str(store.get(SEARXNG_SERVICE, "instance"))
    rows = _view(store, project, at).searxng_history
    assert len(rows) == ATTEMPTS and all("query" in row for row in rows)
    assert rows[-1]["started_at"] == (NOW + PROJECT_GAP).isoformat()
    assert _view(store, project, at + WINDOW + SLOT).searxng_history is None
    store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
    assert _view(store, project, at).searxng_history == rows
    other = str(uuid4())
    store.put("customer_acquisition_projects", other, {"id": other, "product_id": key})
    assert _view(store, project, at).searxng_history is None
    assert _view(store, other, at).searxng_history is None
    store.delete("customer_acquisition_projects", other)
    owner = store.get("customer_acquisition_projects", str(project))
    store.put("customer_acquisition_projects", str(project), {**owner, "customer_account_id": other})
    assert _view(store, project, at).searxng_history is None


async def test_scope_rotation_drops_prior_evidence_and_injected_fields_are_not_exposed(store):
    product, project = _active(store)
    key = str(product.id)
    worker, _ = _worker(store, _page("https://t.me/old_address"), _page())
    await worker.run_once(now=NOW)
    original = store.get(HISTORY, key)
    entry, = original["attempts"]
    bad = {
        **entry, "query": 'site:t.me "unapproved" канал', "http_status": True,
        "detail": "private_detail", "private_extra": "private_body",
        "rows": [{"rank": 1, "reason": "RESERVED", "url": "https://t.me/example?secret=1"}],
    }
    store.put(HISTORY, key, {**original, "attempts": [bad, None, {}, {"attempted": False}]})
    safe, = _view(store, project, NOW).searxng_history
    assert set(safe).isdisjoint({"query", "http_status", "rows", "result_count", "detail", "private_extra"})
    for field in ("project_id", "product_id", "scope"):
        store.put(HISTORY, key, {**original, field: "other"})
        assert _view(store, project, NOW).searxng_history is None
    store.put(HISTORY, key, original)
    profile = store.get("product_intake", key)["product"]
    store.put("product_intake", key, {"product": {**profile, "telegram_search_languages": ["ru"]}})
    assert _view(store, project, NOW).searxng_history is None
    _measure(store, product, project, NOW + SIX)
    await worker.run_once(now=NOW + SIX)
    assert "old_address" not in str(store.get(HISTORY, key))
    fresh, = _view(store, project, NOW + SIX).searxng_history
    assert fresh["started_at"] == (NOW + SIX).isoformat()


async def test_no_legacy_backfill_or_fabricated_page_or_attempt_on_failed_claim(store, monkeypatch):
    product, project = _active(store)
    key = str(product.id)
    worker, calls = _service(store, return_value=())
    with monkeypatch.context() as m:
        m.setattr(store, "replace_snapshots", lambda changes: False)
        await worker.run_once(now=NOW)
    calls.assert_not_called()
    assert store.get(HISTORY, key) is None
    await worker.run_once(now=NOW)
    one, = _view(store, project, NOW).searxng_history
    assert "result_count" not in one and "rows" not in one and "http_status" not in one
    store.delete(HISTORY, key)
    before = _view(store, project, NOW)
    assert before.searxng_summary is not None and "searxng_history" not in before.model_dump()


async def test_audit_records_full_reserve_without_extending_search_or_keeping_unknown_fields(store):
    product, project = _active(store)
    key = str(product.id)
    _measure(store, product, project, NOW, pending_groups=3)
    worker, calls = _worker(store, _page(), _page("https://t.me/new_place", "https://t.me/no_more_room"))
    await worker.run_once(now=NOW)
    state = store.get(SEARXNG_RUN, key)
    old = store.get(HISTORY, key)
    old["attempts"][0].update(raw="untrusted_input")
    store.put(HISTORY, key, old)
    store.put(SEARXNG_RUN, key, {
        **state, "reserve_size": 49, "reserve": [{"handle": f"saved_{i}"} for i in range(49)],
    })
    await worker.run_once(now=NOW + PROJECT_GAP)
    assert await worker.run_once(now=NOW + 2 * PROJECT_GAP) is None
    last, first = _view(store, project, NOW + 2 * PROJECT_GAP).searxng_history
    assert last["reserve_size"] == 50 and last["reserved_count"] == 1 and first["result_count"] == 0
    assert [row["reason"] for row in last["rows"]] == ["RESERVED", "RESERVE_FULL"]
    assert "untrusted_input" not in str(store.get(HISTORY, key)) and len(calls) == 2
