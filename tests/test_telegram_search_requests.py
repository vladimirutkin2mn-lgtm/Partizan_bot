"""Worker integration for extra checks between scheduled Telegram searches."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_autonomous_opportunity_refresh import _mandate

from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE as PROJECT
from app.database_advisory_lock import runtime_advisory_lock
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_search_requests import (
    REFRESH_NAMESPACE as REFRESH,
)
from app.telegram_search_requests import (
    REQUEST_NAMESPACE as REQUEST,
)
from app.telegram_search_requests import SEARCH_LOCK, TelegramSearchRequests

SCHEDULED = dict(prepare_group_memberships=True, prospect_telegram=True)


def bind_search_owner(store, project_id):
    project = store.get(PROJECT, str(project_id))
    account = str(uuid4())
    ticket = uuid4().hex
    project.update(
        customer_account_id=account, customer_token_hash=hashlib.sha256(ticket.encode()).hexdigest()
    )
    store.put(PROJECT, str(project_id), project)
    store.put("customer_accounts", account, {"id": account, "project_ids": [str(project_id)]})
    store.put("customer_account_project_access", f"{account}:{project_id}", {"customer_token": ticket})
    return project


@pytest.fixture
def cycle(monkeypatch):
    store = MemoryRuntimeStateStore()
    mandate = _mandate()
    key = str(mandate.product_id)
    owner = uuid4()
    project = {
        "id": str(owner),
        "product_id": key,
        "channel_preferences": {"TELEGRAM": "AUTO"},
    }
    store.put(PROJECT, str(owner), project)
    project = bind_search_owner(store, owner)
    store.put("growth_mandate", key, mandate.model_dump(mode="json"))
    now = datetime.now(UTC)
    prior = {
        "product_id": key,
        "status": "REFRESHED",
        "last_success_at": (now - timedelta(hours=2)).isoformat(),
        "next_attempt_at": (now + timedelta(hours=4)).isoformat(),
        "next_attempt_reason": "NORMAL_DISCOVERY_INTERVAL",
    }
    store.put(REFRESH, key, prior)
    distribution = SimpleNamespace(opportunities=[], opportunity_count=0)
    audience = SimpleNamespace(discover=AsyncMock(return_value=distribution))
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)
    path = "app.autonomous_opportunity_refresh."
    monkeypatch.setattr(path + "product_intake_service.get_product", lambda pid: SimpleNamespace(id=pid))
    monkeypatch.setattr(path + "icp_service.get", lambda pid: SimpleNamespace(icps=[]))
    monkeypatch.setattr(path + "customer_live_opportunity_service.list_for_project", lambda _: [])
    for name in ("list_identities", "list_policies", "list_campaign_slots"):
        monkeypatch.setattr(path + "distribution_control_plane_service." + name, lambda: [])
    monkeypatch.setattr(path + "distribution_play_service.generate", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_check_round", AsyncMock(return_value=distribution))
    return SimpleNamespace(
        store=store,
        key=key,
        owner=owner,
        service=service,
        prior=prior,
        project=project,
        mandate=mandate,
        requests=TelegramSearchRequests(store),
        discovery=audience.discover,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_only_recurring_worker_can_take_a_request_and_it_preserves_the_timer(cycle, legacy):
    c = cycle
    if legacy:
        c.store.put(REFRESH, c.key, {**c.prior, "next_attempt_at": None})
    rid = uuid4()
    queued = c.requests.enqueue(c.owner, rid)
    assert queued.state == "QUEUED" and not queued.joins_allowed
    assert c.requests.enqueue(c.owner, uuid4()) == queued
    for args in ({}, {**SCHEDULED, "product_id": c.mandate.product_id}, {**SCHEDULED, "force": True}):
        if legacy and args.get("force"):
            continue
        assert (await c.service.run_once(**args))[0]["status"] == "NOT_DUE"
    assert c.requests.view(c.owner).state == "QUEUED" and not c.discovery.called
    (row,) = await c.service.run_once(**SCHEDULED)
    assert row.get("manual_search") is True, row
    assert row["next_attempt_at"] == c.prior["next_attempt_at"]
    assert c.store.get(REFRESH, c.key) == row
    done = c.requests.view(c.owner)
    assert done.state == "COMPLETED" and done.reason == "COOLDOWN" and done.request_id == rid
    assert done.retry_at >= done.completed_at + timedelta(minutes=15)
    assert c.requests.enqueue(c.owner, uuid4()) == done
    assert (await c.service.run_once(**SCHEDULED))[0]["status"] == "NOT_DUE"
    assert c.discovery.await_count == 1
    assert c.requests.view(c.owner, now=done.retry_at).can_request
    # A network retry of the accepted UUID must be harmless even after cooldown.
    c.store.put(REQUEST, c.key, {**c.store.get(REQUEST, c.key), "retry_at": None})
    assert c.requests.enqueue(c.owner, rid).state == "COMPLETED"
    assert c.requests.enqueue(c.owner, uuid4()).state == "QUEUED"


@pytest.mark.asyncio
async def test_a_due_timer_and_pending_request_share_one_search(cycle):
    c = cycle
    c.requests.enqueue(c.owner, uuid4())
    c.store.put(REFRESH, c.key, {**c.prior, "next_attempt_at": c.prior["last_success_at"]})
    (row,) = await c.service.run_once(**SCHEDULED)
    assert row["status"] == "REFRESHED" and not row.get("manual_search")
    assert datetime.fromisoformat(row["next_attempt_at"]) == (
        datetime.fromisoformat(row["last_success_at"]) + timedelta(hours=6)
    )
    assert c.requests.view(c.owner).state == "COMPLETED"
    assert (await c.service.run_once(**SCHEDULED))[0]["status"] == "NOT_DUE"
    c.discovery.assert_awaited_once()


@pytest.mark.asyncio
async def test_parallel_requests_and_worker_reentry_do_not_repeat_a_search(cycle):
    c = cycle
    with runtime_advisory_lock(c.store, SEARCH_LOCK, c.key):
        assert c.requests.enqueue(c.owner, uuid4()).reason == "SEARCH_IN_PROGRESS"
        assert not c.store.get(REQUEST, c.key)
    req = c.requests.enqueue(c.owner, uuid4())
    entered, finish = asyncio.Event(), asyncio.Event()

    async def discover(*_):
        entered.set()
        await finish.wait()
        return SimpleNamespace(opportunities=[], opportunity_count=0)

    c.discovery.side_effect = discover
    first = asyncio.create_task(c.service.run_once(**SCHEDULED))
    await asyncio.wait_for(entered.wait(), timeout=2)
    running = c.requests.enqueue(c.owner, uuid4())
    assert running.state == "RUNNING" and running.request_id == req.request_id
    assert (await c.service.run_once(**SCHEDULED))[0]["reason"] == "SEARCH_IN_PROGRESS"
    finish.set()
    await first
    assert c.requests.view(c.owner).state == "COMPLETED"
    c.discovery.assert_awaited_once()


@pytest.mark.asyncio
async def test_extra_failure_keeps_old_success_and_backoff_is_local(cycle):
    c = cycle
    c.requests.enqueue(c.owner, uuid4())
    c.discovery.side_effect = ValueError("provider secret")
    (row,) = await c.service.run_once(**SCHEDULED)
    assert row["status"] == "FAILED" and row["manual_search"] and c.store.get(REFRESH, c.key) == c.prior
    done = c.requests.view(c.owner)
    assert done.state == "FAILED" and done.reason == "RETRY" and not done.can_request
    assert "provider secret" not in str(done) + str(c.store.get(REQUEST, c.key))
    assert (await c.service.run_once(**SCHEDULED))[0]["status"] == "NOT_DUE"
    c.discovery.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_product_wait_survives_a_new_mandate_without_disclosing_the_request(cycle, monkeypatch, retry):
    c = cycle
    if retry:
        until = datetime.now(UTC) + timedelta(hours=12)
        monkeypatch.setattr(c.service, "_next_source_retry", lambda *a, **kw: until)
    c.requests.enqueue(c.owner, uuid4())
    await c.service.run_once(**SCHEDULED)
    prior = c.requests.view(c.owner)
    c.store.put("growth_mandate", c.key, {**c.mandate.model_dump(mode="json"), "version": 2})
    view = c.requests.enqueue(c.owner, uuid4())
    assert view.reason == ("RETRY" if retry else "COOLDOWN") and not view.can_request
    assert view.retry_at == prior.retry_at and view.state == "IDLE"
    assert view.request_id is None and view.requested_at is None
    assert c.store.get(REQUEST, c.key)["state"] == "COMPLETED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "pause",
        "channel_off",
        "revoked",
        "different_owner",
        "token_rotated",
        "owner_access_removed",
        "new_mandate",
        "moved",
        "duplicate_project",
        "flood",
        "retry",
        "source",
        "expired",
        "interrupted",
    ],
)
async def test_queued_requests_obey_live_limits_and_are_never_replayed(cycle, change):
    c = cycle
    key = str(c.owner)
    assert c.requests.enqueue(c.owner, uuid4()).state == "QUEUED"
    if change == "pause":
        c.store.put(PROJECT, key, {**c.project, "autopilot_pause_reason": "CUSTOMER"})
    elif change == "channel_off":
        c.store.put(PROJECT, key, {**c.project, "channel_preferences": {"TELEGRAM": "OFF"}})
    elif change == "revoked":
        c.store.put("customer_telegram_automation_authorization", key, {"status": "REVOKED"})
    elif change == "different_owner":
        c.store.put(PROJECT, key, {**c.project, "customer_account_id": str(uuid4())})
    elif change == "token_rotated":
        c.store.put(PROJECT, key, {**c.project, "customer_token_hash": "invalidated"})
    elif change == "owner_access_removed":
        c.store.delete("customer_account_project_access", f"{c.project['customer_account_id']}:{key}")
    elif change == "moved":
        c.store.put(PROJECT, key, {**c.project, "product_id": str(uuid4())})
    elif change == "duplicate_project":
        other = str(uuid4())
        c.store.put(PROJECT, other, {**c.project, "id": other})
    elif change == "new_mandate":
        c.store.put("growth_mandate", c.key, {**c.mandate.model_dump(mode="json"), "version": 2})
    elif change == "flood":
        record_research_flood_wait(c.store, 600)
    elif change == "retry":
        c.store.put(REFRESH, c.key, {**c.prior, "status": "FAILED"})
    elif change == "source":
        c.store.put(REFRESH, c.key, {**c.prior, "next_attempt_reason": "AWAITING_SOURCE_RETRY"})
    elif change == "expired":
        c.store.put(
            REQUEST, c.key, {**c.store.get(REQUEST, c.key), "requested_at": c.prior["last_success_at"]}
        )
        assert c.requests.view(c.owner).state == "EXPIRED"
    elif change == "interrupted":
        c.requests.claim(c.mandate, datetime.now(UTC))
    assert (await c.service.run_once(**SCHEDULED))[0]["status"] == "NOT_DUE"
    expected = {"expired": "EXPIRED", "interrupted": "FAILED"}.get(change, "CANCELLED")
    assert c.store.get(REQUEST, c.key)["state"] == expected
    if change in {"flood", "source", "retry"}:
        block = c.requests.enqueue(c.owner, uuid4())
        assert block.reason == ("FLOOD_WAIT" if change == "flood" else "RETRY") and not block.can_request
    assert (await c.service.run_once(**SCHEDULED))[0]["status"] == "NOT_DUE"
    c.discovery.assert_not_awaited()
