"""Exercise reviewed card edits through the regular worker without network or live accounts."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from test_autonomous_opportunity_refresh import _mandate
from test_product_card_revisions import Provider, confirmation, facts, seed
from test_telegram_search_requests import SCHEDULED, bind_search_owner

from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.customer_autopilot import CustomerAutopilotService
from app.customer_product_card import ProductCardService
from app.customer_product_rescan import HISTORY_NAMESPACE, PROJECT_NAMESPACE
from app.icp_agent import ICPEngine
from app.icp_service import ICP_NAMESPACE, InMemoryICPService
from app.product_intake import PRODUCT_INTAKE_NAMESPACE
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_search_requests import REFRESH_NAMESPACE, TelegramSearchRequests
from app.workspace_llm_attribution import scheduled_workspace_llm_work


@pytest.fixture
async def edited(monkeypatch):
    store = MemoryRuntimeStateStore()
    intake, pid, old = await seed(store)
    key = str(old.id)
    project = bind_search_owner(store, pid)
    project.update(channel_preferences={"TELEGRAM": "AUTO"}, launch_unlocked=True)
    store.put(PROJECT_NAMESPACE, str(pid), project)
    owner = project["customer_account_id"]
    mandate = _mandate().model_copy(update={"product_id": old.id, "autonomous_approve": False})
    store.put("growth_mandate", key, mandate.model_dump(mode="json"))

    provider = Provider(ICPEngine(None)._fallback_generation(old.model_dump(mode="json")))
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: provider)
    web, worker = InMemoryICPService(store), InMemoryICPService(store)
    previous = await web.generate(old)
    assert worker.get(old.id) == previous
    card = ProductCardService(store)
    draft = await card.draft(pid, owner)
    updated = facts("SalesCoach")
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: Provider(updated))
    await card.save(pid, owner, confirmation(draft, updated))
    current = intake.get_product(old.id)
    assert current.revision_id != old.revision_id
    project = store.get(PROJECT_NAMESPACE, str(pid))
    assert project["research_state"] == "NOT_STARTED" and project["research_requires_refresh"]
    provider.calls.clear()
    provider.result = ICPEngine(None)._fallback_generation(current.model_dump(mode="json"))

    distribution = SimpleNamespace(opportunities=[], opportunity_count=0)
    audience = SimpleNamespace(discover=AsyncMock(return_value=distribution))
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)
    path = "app.autonomous_opportunity_refresh."
    monkeypatch.setattr(path + "product_intake_service", intake)
    monkeypatch.setattr(path + "icp_service", worker)
    monkeypatch.setattr(path + "customer_live_opportunity_service.list_for_project", lambda _: [])
    for name in ("list_identities", "list_policies", "list_campaign_slots"):
        monkeypatch.setattr(path + "distribution_control_plane_service." + name, lambda: [])
    planning = Mock(return_value=None)
    monkeypatch.setattr(path + "distribution_play_service.generate", planning)
    monkeypatch.setattr(service, "_check_round", AsyncMock(return_value=distribution))
    memberships = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "_prepare_saved_memberships_for_review", memberships)
    return SimpleNamespace(
        store=store, pid=pid, key=key, project=project, current=current, previous=previous,
        service=service, discover=audience.discover, planning=planning, memberships=memberships,
        web=web, worker=worker, provider=provider, requests=TelegramSearchRequests(store),
    )


async def run(c, *, scheduled=True, **kwargs):
    with scheduled_workspace_llm_work(scheduled):
        (result,) = await c.service.run_once(**{**SCHEDULED, **kwargs})
    return result


@pytest.mark.parametrize("manual", [False, True])
async def test_recovers_current_revision_and_keeps_permissions_and_timer(edited, manual, monkeypatch):
    c = edited
    if manual:
        now = datetime.now(UTC)
        next_at = (now + timedelta(hours=4)).isoformat()
        c.store.put(REFRESH_NAMESPACE, c.key, {
            "product_id": c.key, "status": "REFRESHED", "next_attempt_at": next_at,
            "last_success_at": (now - timedelta(hours=2)).isoformat(),
            "next_attempt_reason": "NORMAL_DISCOVERY_INTERVAL",
        })
        assert c.requests.enqueue(c.pid, uuid4()).state == "QUEUED"
        c.store.delete(ICP_NAMESPACE, c.key)
    costs = []

    @contextmanager
    def capture_costs(store, product_id):
        assert store is c.store and product_id == c.current.id
        before = len(c.provider.calls)
        yield
        costs.append(len(c.provider.calls) - before)

    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.scheduled_workspace_llm_cost_context", capture_costs,
    )
    mandate = c.store.get("growth_mandate", c.key)
    record = await run(c)
    assert record["status"] == "REFRESHED", record
    assert costs == [1, 0]
    assert c.store.get("growth_mandate", c.key) == mandate
    assert c.store.get(PROJECT_NAMESPACE, str(c.pid)) == c.project
    product, segments = c.discover.await_args.args
    assert product == c.current and segments.product_revision_id == c.current.revision_id
    assert segments != c.previous and segments == c.worker.get(c.current.id) == c.web.get(c.current.id)
    assert all("negotiations" in item.pain for item in segments.icps)
    if manual:
        assert record["manual_search"] and record["next_attempt_at"] == next_at
        assert c.requests.view(c.pid).state == "COMPLETED"
        c.memberships.assert_not_awaited()
    assert (await run(c))["status"] == "NOT_DUE"
    assert len(c.provider.calls) == 1


async def test_reuses_web_segments_despite_stale_worker_cache(edited):
    c = edited
    ready = await c.web.generate(c.current)
    c.provider.calls.clear()
    assert (await run(c))["status"] == "REFRESHED"
    assert c.discover.await_args.args[1] == ready
    assert c.provider.calls == []


async def test_concurrent_web_generation_blocks_another_call(edited, monkeypatch):
    c = edited
    original = c.provider.parse

    async def during_web_generation(*args, **kwargs):
        record = await run(c)
        assert record["status"] == "FAILED" and record["retry_delay_seconds"] == 900
        c.discover.assert_not_awaited()
        c.memberships.assert_not_awaited()
        return await original(*args, **kwargs)

    monkeypatch.setattr(c.provider, "parse", during_web_generation)
    ready = await c.web.get_or_generate(c.current)
    assert c.worker.get(c.current.id) == ready and len(c.provider.calls) == 1


async def test_permission_lost_during_generation_also_blocks_the_next_search(edited, monkeypatch):
    c = edited
    original = c.provider.parse

    async def revoke(*args, **kwargs):
        c.store.put("customer_telegram_automation_authorization", str(c.pid), {"status": "REVOKED"})
        return await original(*args, **kwargs)

    monkeypatch.setattr(c.provider, "parse", revoke)
    assert (await run(c))["status"] == "FAILED"
    assert c.worker.get(c.current.id).product_revision_id == c.current.revision_id
    c.store.delete(REFRESH_NAMESPACE, c.key)
    assert (await run(c))["status"] == "FAILED"
    assert len(c.provider.calls) == 1
    c.memberships.assert_not_awaited()
    c.discover.assert_not_awaited()


@pytest.mark.parametrize("case", [
    "preview", "forced", "unmarked", "unconfirmed", "paused", "inactive", "wrong_revision",
    "wrong_history", "no_history", "no_change", "ambiguous", "revoked", "draft", "legacy", "different_marker",
])
async def test_never_regenerates_without_a_confirmed_change_and_live_authorization(edited, case):
    c = edited
    project = c.project
    project.update({
        "unmarked": {"research_requires_refresh": False},
        "unconfirmed": {"understanding_confirmed": False},
        "paused": {"status": "PAUSED"},
        "inactive": {"channel_preferences": {"TELEGRAM": "OFF"}},
        "wrong_revision": {"product_revision_id": c.previous.product_revision_id},
        "no_history": {"product_revision_scan_id": str(uuid4())},
    }.get(case, {}))
    c.store.put(PROJECT_NAMESPACE, str(c.pid), project)
    history_key = f"{c.pid}:{project['product_revision_scan_id']}"
    history = c.store.get(HISTORY_NAMESPACE, history_key)
    row = c.store.get(PRODUCT_INTAKE_NAMESPACE, c.key)
    if case == "wrong_history":
        history["changed_by"] = str(uuid4())
    if case == "legacy":
        history.pop("telegram_refresh_revision_id", None)
    if case == "different_marker":
        history["telegram_refresh_revision_id"] = c.previous.product_revision_id
    if case == "no_change":
        history["old_product"] = history["new_product"]
        row.pop("starting_move_legacy_invalidated", None)
    if case == "draft":
        row["product"]["status"] = "DRAFT"
    if history:
        c.store.put(HISTORY_NAMESPACE, history_key, history)
    c.store.put(PRODUCT_INTAKE_NAMESPACE, c.key, row)
    if case == "ambiguous":
        other = str(uuid4())
        c.store.put(PROJECT_NAMESPACE, other, {**project, "id": other})
    if case == "revoked":
        c.store.put("customer_telegram_automation_authorization", str(c.pid), {"status": "REVOKED"})
    result = await run(c, scheduled=case != "preview", force=case == "forced")
    assert result["status"] == "FAILED"
    assert c.provider.calls == []
    c.memberships.assert_not_awaited()
    c.discover.assert_not_awaited()
    c.planning.assert_not_called()


@pytest.mark.parametrize("case", ["provider_error", "stale", "paused", "changed", "mandate", "marker"])
async def test_aborts_before_memberships_or_discovery_if_recovery_fails(edited, case, monkeypatch):
    c = edited

    async def recover(product):
        if case == "provider_error":
            raise RuntimeError("private provider error")
        if case == "stale":
            return c.previous
        if case == "paused":
            c.store.put(PROJECT_NAMESPACE, str(c.pid), {**c.project, "status": "PAUSED"})
        if case == "changed":
            row = c.store.get(PRODUCT_INTAKE_NAMESPACE, c.key)
            row["product"]["name"] = "Concurrent edit"
            c.store.put(PRODUCT_INTAKE_NAMESPACE, c.key, row)
        if case == "mandate":
            mandate = c.store.get("growth_mandate", c.key)
            c.store.put("growth_mandate", c.key, {**mandate, "version": mandate["version"] + 1})
        if case == "marker":
            key = f"{c.pid}:{c.project['product_revision_scan_id']}"
            history = c.store.get(HISTORY_NAMESPACE, key)
            history.pop("telegram_refresh_revision_id")
            c.store.put(HISTORY_NAMESPACE, key, history)
        return c.previous.model_copy(update={"product_revision_id": product.revision_id})

    monkeypatch.setattr(c.worker, "get_or_generate", recover)
    record = await run(c)
    assert record["status"] == "FAILED" and record["retry_delay_seconds"] == 900
    assert "private" not in str(record)
    assert (await run(c))["reason"] == "PERSISTENT_RETRY_BACKOFF"
    c.memberships.assert_not_awaited()
    c.discover.assert_not_awaited()
    c.planning.assert_not_called()


@pytest.fixture
def autopilot(edited, monkeypatch):
    c = edited
    service = CustomerAutopilotService(c.store)
    path = "app.customer_autopilot."
    monkeypatch.setattr(path + "customer_funnel_service.get_project_payload", lambda *_: (
        c.store.get(PROJECT_NAMESPACE, str(c.pid))
    ))
    analytics = Mock(return_value=SimpleNamespace(
        total_spend=12.5, total_paid_users=3, total_revenue=36.0, blended_cac=4.17, blended_roas=2.88,
    ))
    monkeypatch.setattr(path + "distribution_analytics_service.product_analytics", analytics)
    provider = Mock(return_value=SimpleNamespace(requires_reconciliation=False))
    monkeypatch.setattr(path + "customer_paid_campaign_lifecycle_service.pause_product", provider)
    rail = Mock()
    monkeypatch.setattr(service._balance, "pause_rail", rail)
    return SimpleNamespace(service=service, provider=provider, rail=rail, analytics=analytics)


@pytest.mark.parametrize("legacy", [False, True])
async def test_owner_can_pause_without_resuming_or_replaying_old_plans(edited, autopilot, legacy):
    c, a = edited, autopilot
    if legacy:
        key = f"{c.pid}:{c.project['product_revision_scan_id']}"
        history = c.store.get(HISTORY_NAMESPACE, key)
        history.pop("telegram_refresh_revision_id", None)
        c.store.put(HISTORY_NAMESPACE, key, history)
    mandate = c.store.get("growth_mandate", c.key)
    before = a.service.overview(c.pid, "owner")
    assert before.product_id == c.current.id and before.autopilot_status == "ACTIVE"
    assert not before.setup_complete and not before.running_experiments and not before.waiting_experiments
    assert before.paid_customers == 3 and before.growth_balance.acquisition_spend_usd == 12.5
    assert c.store.get("growth_mandate", c.key) == mandate
    after = a.service.set_status(c.pid, "owner", "PAUSED")
    assert after.autopilot_status == "PAUSED" and not after.setup_complete
    assert after.product_id == c.current.id and after.paid_customers == 3
    assert c.store.get(PROJECT_NAMESPACE, str(c.pid))["research_state"] == "NOT_STARTED"
    current = c.store.get("growth_mandate", c.key)
    assert current == {
        **mandate, "version": mandate["version"] + 1, "status": "PAUSED", "updated_at": current["updated_at"],
    }
    a.rail.assert_called_once_with(c.pid, "CUSTOMER")
    a.provider.assert_called_once()
    assert a.provider.call_args.args == (c.current.id,)
    with pytest.raises(ValueError, match="research"):
        a.service.set_status(c.pid, "owner", "ACTIVE")
    assert c.store.get("growth_mandate", c.key) == current
    assert await c.service.run_once(**SCHEDULED) == []


@pytest.mark.parametrize("case", ["wrong_owner", "ambiguous", "unmarked", "revoked"])
async def test_no_new_access_to_pause_or_payment_history(edited, autopilot, case):
    c, a = edited, autopilot
    if case == "wrong_owner":
        c.store.put(PROJECT_NAMESPACE, str(c.pid), {**c.project, "customer_account_id": str(uuid4())})
    if case == "ambiguous":
        other = str(uuid4())
        c.store.put(PROJECT_NAMESPACE, other, {**c.project, "id": other})
    if case == "unmarked":
        c.store.put(PROJECT_NAMESPACE, str(c.pid), {**c.project, "research_requires_refresh": False})
    if case == "revoked":
        previous = c.store.get("growth_mandate", c.key)
        c.store.put("growth_mandate", c.key, {**previous, "status": "REVOKED"})
    mandate = c.store.get("growth_mandate", c.key)
    before = a.service.overview(c.pid, "owner")
    assert before.autopilot_status == "RESEARCHING" and before.product_id is None
    with pytest.raises(ValueError, match="research"):
        a.service.set_status(c.pid, "owner", "PAUSED")
    assert c.store.get("growth_mandate", c.key) == mandate
    a.analytics.assert_not_called()
    a.rail.assert_not_called()
    a.provider.assert_not_called()


async def test_pause_never_overwrites_a_parallel_mandate_revocation(edited, autopilot, monkeypatch):
    c, a = edited, autopilot
    replace = c.store.replace_snapshots

    def revoke(changes):
        old = c.store.get("growth_mandate", c.key)
        c.store.put("growth_mandate", c.key, {**old, "status": "REVOKED"})
        return replace(changes)

    monkeypatch.setattr(c.store, "replace_snapshots", revoke)
    with pytest.raises(ValueError, match="changed"):
        a.service.set_status(c.pid, "owner", "PAUSED")
    assert c.store.get("growth_mandate", c.key)["status"] == "REVOKED"
    assert c.store.get(PROJECT_NAMESPACE, str(c.pid)) == c.project
    a.provider.assert_not_called()
    a.rail.assert_not_called()
