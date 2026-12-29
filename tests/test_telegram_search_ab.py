"""Scheduled worker, real in-memory grants and fake provider transports only."""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from test_autonomous_opportunity_refresh_adaptive import adaptive_refresh  # noqa: F401
from test_telegram_audience_semantic_fit import _icp, _metadata, _product
from test_telegram_shadow_window import GRANT, NOW, SENDER, SHA, SIX, _manage, live_shape  # noqa: F401
from test_telegram_tgstat_catalog import FakeSource, PaidSpy, _engine
from test_telegram_tgstat_catalog import _icp as _topic
from test_telegram_tgstat_catalog import _product as _profile

from app import telegram_search_ab as ab
from app import workspace_llm_cost_pilot as scope
from app.autonomy_schemas import GrowthMandateView
from app.product_revisions import product_revision
from app.telegram_audience_semantic_fit import (
    AUDIENCE_FIT_BUDGET_NAMESPACE,
    AudienceFitJudgment,
    TelegramAudienceSemanticFit,
)
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_research import TelegramResearchConnector
from app.telegram_search_experiment import Requests, schedule
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_tgstat_catalog import TGStatCatalogExpansion

MINUTE = timedelta(minutes=1)


@pytest.fixture
def env(live_shape, monkeypatch):  # noqa: F811
    store, settings, project = live_shape
    sender = store.get(SENDER, project)
    connected = min(NOW, datetime.now(UTC)) - SIX
    store.put(SENDER, project, {**sender, "connected_at": connected.isoformat()})
    monkeypatch.setattr(ab, "get_settings", lambda: settings)
    return SimpleNamespace(store=store, settings=settings, project=project, key=scope._PRODUCT_ID)


def design(start=NOW, seed=0, *, paid=0, budget=0, free=1):
    caps = Requests(native=free, similar=free, tgstat=free, web=free, paid=paid)
    return ab.Design(start=start, minutes=360, pairs=1, seed=seed, caps=caps, budget_usd_cents=budget)


def manage(e, action, plan=None, approved=None, now=NOW):
    return ab.manage(e.store, e.settings, action=action, design=plan, approved=approved,
                     now=now, release=SHA)


def start(e, plan=None):
    plan = plan or design()
    preview = manage(e, "preview", plan, now=plan.start)
    assert isinstance(preview, dict), preview
    assert manage(e, "start", plan, preview["scope"], now=plan.start) == "scheduled"
    return schedule(ab._read(e.store.get(ab.CONTROL, e.project)).plan)


def test_default_off_preapproval_replay_and_exact_half_open_boundaries(env):
    e = env
    before = deepcopy(e.store._payloads)
    plan = design()
    preview = manage(e, "preview", plan)
    assert ab.current(e.store, e.key, e.project, NOW) is None
    assert manage(e, "start", design(seed=1), preview["scope"]) == "blocked"
    assert manage(e, "start", plan) == "blocked"
    assert e.store._payloads == before
    e.store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, "change", {"product_id": e.key})
    assert manage(e, "start", plan, preview["scope"]) == "blocked"
    first, second = start(e)
    assert (first.arm, second.arm) == ("B", "A")
    assert manage(e, "start", plan, preview["scope"]) == "existing"
    assert ab.current(e.store, e.key, e.project, NOW - MINUTE) is None
    assert ab.current(e.store, e.key, str(uuid4()), NOW) is None
    assert ab.current(e.store, str(uuid4()), e.project, NOW) is None
    assert ab.current(e.store, e.key, e.project, NOW) == first
    assert ab.current(e.store, e.key, e.project, first.end) == second
    assert ab.current(e.store, e.key, e.project, second.end) is None
    assert manage(e, "stop") == "stopped"
    assert not ab.reserve_request(e.store, first, "web", NOW)
    assert manage(e, "start", plan, preview["scope"]) == "existing"


def test_never_replace_running_observer(env, live_shape):  # noqa: F811
    assert _manage(live_shape) == "started"
    before = deepcopy(env.store._payloads)
    assert manage(env, "preview", design()) == "blocked"
    assert env.store._payloads == before


@pytest.mark.parametrize("change", ["sender", "grant", "access", "version", "tariff", "release"])
def test_live_binding_rechecked_before_dispatch(env, change):
    e = env
    w, _ = start(e)
    if change == "release":
        e.settings.partizan_release_sha = "f" * 40
    elif change == "tariff":
        e.settings.workspace_llm_cost_tariffs_json = "{}"
    else:
        ns, key, patch = {
            "sender": (SENDER, e.project, {"telegram_user_id": 571}),
            "grant": (GRANT, e.project, {"allow_community_joins": True}),
            "access": (scope.CUSTOMER_PROJECT_NAMESPACE, e.project, {"customer_token_hash": "bad"}),
            "version": ("growth_mandate", e.key, {"version": 12}),
        }[change]
        e.store.put(ns, key, {**e.store.get(ns, key), **patch})
    assert ab.current(e.store, e.key, e.project, NOW) is None
    assert not ab.reserve_request(e.store, w, "web", NOW)


@pytest.mark.parametrize("source", ["native", "similar", "tgstat", "web"])
def test_atomic_reservation_no_retry_or_reuse_of_old_window(env, source):
    first, second = start(env)
    store = env.store
    store.put("ordinary", "taken", {"reserved": True})
    assert not ab.reserve_request(store, first, source, NOW, changes=[("ordinary", "taken", None, {})])
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda _: ab.reserve_request(store, first, source, NOW), range(6))) == 1
    assert not ab.reserve_request(store, second, source, second.start)
    ab.finish_request(store, first, source, second.start)
    assert not ab.reserve_request(store, second, source, second.start)
    assert not ab.reserve_request(store, first, source, second.start)


def test_no_extra_round_near_boundary_or_during_shared_pause(env):
    first, second = start(env)
    assert ab.expanding(env.store, first, first.end - 15 * MINUTE)
    assert not ab.expanding(env.store, first, first.end - 14 * MINUTE)
    assert not ab.expanding(env.store, second, second.start)
    record_research_flood_wait(env.store, 900, now=NOW)
    assert not ab.expanding(env.store, first, NOW)


@pytest.mark.parametrize("allowed", [0, 1])
async def test_both_source_limits_cover_real_adapter_and_catalog_with_fake_transport(env, allowed):
    e = env
    product = _profile()
    product.id = UUID(e.key)
    profile = dict(vars(product), id=e.key, status="CONFIRMED")
    e.store.put("product_intake", e.key, {"product": profile})
    e.store.put("icp_generation", e.key, {
        "product_id": e.key, "product_revision_id": product_revision(profile),
        "icps": [dict(vars(_topic()), id=str(uuid4()), product_id=e.key)],
    })
    first, _ = start(e, design(datetime.now(UTC), free=allowed))
    saved = e.store.get("growth_mandate", e.key)
    native, source, paid = AsyncMock(spec=TelegramResearchConnector), FakeSource(), PaidSpy()
    native.discover.return_value = []
    catalog = TGStatCatalogExpansion(e.store, source=source, enabled=True)
    engine = _engine(e.store, product, catalog, native, paid)
    e.store.put("growth_mandate", e.key, saved)
    with ab.dispatch(e.store, first):
        await engine.discover(product, [_topic()])
    assert native.discover.await_count == len(source.calls) == allowed
    assert not paid.calls
    counts = e.store.get(ab.CONTROL, e.project)["counts"].get(ab.tag(first), {})
    assert counts.get("confirmed", {}) == ({"native": 1, "tgstat": 1} if allowed else {})


@pytest.mark.parametrize("failed", [False, True])
async def test_paid_fit_uses_both_limits_and_never_retries_unknown(env, monkeypatch, failed):
    e = env
    e.settings.telegram_audience_semantic_enabled = True
    assert manage(e, "preview", design(paid=1, budget=20)) == "blocked"
    tariffs = Path("ops/femdom/workspace_llm_cost_tariffs.json")
    e.settings.workspace_llm_cost_tariffs_json = tariffs.read_text()
    monkeypatch.setattr("app.telegram_audience_semantic_fit.get_settings", lambda: e.settings)
    unit = ab._unit_cents(e.settings)
    first, _ = start(e, design(datetime.now(UTC), paid=2, budget=unit))
    judge = AsyncMock(return_value=AudienceFitJudgment(
        verdict="ADJACENT", confidence=0.95, rationale="Indirect", evidence=["Клуб БДСМ"],
    ))
    if failed:
        judge.side_effect = TimeoutError()
    fit = TelegramAudienceSemanticFit(e.store, enabled=True, judge=judge)
    product = _product()
    product.id = UUID(e.key)
    with ab.dispatch(e.store, first):
        for name in ("alpha_club", "bravo_club"):
            await fit.evaluate(product=product, icp=_icp(), handle=name, title=name, metadata=_metadata())
    assert judge.await_count == 1
    assert len(e.store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)) == 1
    raw = e.store.get(ab.CONTROL, e.project)
    assert raw["counts"][ab.tag(first)]["reserved_cents"] == unit
    assert ("paid" in raw["pending"]) == failed


@pytest.mark.parametrize("case", ["complete", "missing", "failed", "unknown", "external"])
def test_report_requires_matching_coverage_and_handles_missing_costs(env, monkeypatch, case):
    e = env
    windows = start(e)
    mandate = GrowthMandateView.model_validate(e.store.get("growth_mandate", e.key))
    assert ab.report(e.store, e.settings, NOW)["communities"] is None
    for i, w in enumerate(windows):
        at = w.start + MINUTE
        monkeypatch.setattr(ab, "datetime", SimpleNamespace(now=lambda _, at=at: at))
        assert ab.begin(e.store, mandate, e.project, w.start, scheduled=True) == w
        if not i and case == "missing":
            continue
        if not i and case == "unknown":
            assert ab.reserve_request(e.store, w, "native", at)
        if not i and case == "external":
            assert ab.begin(e.store, mandate, e.project, at, scheduled=False) is None
        row = dict(status="REFRESHED", product_id=e.key, telegram_preflight_project_id=e.project,
                   telegram_ab_window=ab.tag(w), attempted_at=w.start.isoformat(),
                   last_success_at=at.isoformat(), telegram_preflight_check_failed=0,
                   adaptive_discovery_rounds=1)
        e.store.put(REFRESH_NAMESPACE, e.key, row)
        e.store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, "new", {
            "product_id": e.key, "first_seen_at": NOW.isoformat(),
            "native_snapshot": {"native_research_status": "VERIFIED", "telegram_entity_id": 1234567},
        })
        ab.record(e.store, w, row, ({1234567}, set()), at, partial=case == "failed")
    result = ab.report(e.store, e.settings, windows[-1].end)
    assert "1234567" not in json.dumps(result) and e.project not in json.dumps(result)
    assert all(r["actual_billed_usd"] is None for r in result["windows"])
    assert result["observed_delta_b_minus_a"] == (1 if case == "complete" else None)
    assert result["winner"] is None


@pytest.mark.parametrize("case", ["A", "B", "revoked", "forced", "paused"])
async def test_worker_switches_actual_round_with_full_inventory_without_joins(
    env, monkeypatch, adaptive_refresh, case,  # noqa: F811
):
    e = env
    service, audience, _, _ = adaptive_refresh
    service._store = e.store
    e.store.delete(REFRESH_NAMESPACE, e.key)
    e.store.put("growth_mandate", e.key, {
        **e.store.get("growth_mandate", e.key), "allowed_actions": ["COMMENT"],
    })
    first, _ = start(e, design(datetime.now(UTC), seed=int(case == "A")))
    join = AsyncMock(return_value={})
    monkeypatch.setattr(service, "_prepare_saved_memberships_for_review", join)
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(
        return_value=TelegramOpportunityPreflightResult(status="READY"),
    ))
    audience.live = lambda: [
        SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                        url=f"https://t.me/{name}/1")
        for name in ("alpha", "bravo", "charlie", "delta", "echoo")
    ]
    prospect = AsyncMock()
    audience.prospect_telegram = prospect
    original = audience.discover

    async def discover(*args, **kwargs):
        assert ab.assigned(e.store, e.key) == (None if case == "forced" else first)
        if case == "revoked":
            e.store.put(GRANT, e.project, {**e.store.get(GRANT, e.project), "status": "PAUSED"})
        if case == "paused":
            record_research_flood_wait(e.store, 300)
        return await original(*args, **kwargs)

    monkeypatch.setattr(audience, "discover", discover)
    row, = await service.run_once(interval_seconds=21600, prospect_telegram=True,
                                  prepare_group_memberships=True, force=case == "forced")
    assert ab.assigned(e.store, e.key) is None
    assert audience.discover_calls == 1
    join.assert_not_awaited()
    if case == "revoked":
        assert row["status"] == "FAILED" and not audience.adaptive_calls
        assert "telegram_ab_window" not in row
        return
    assert row["status"] == "REFRESHED" and row["telegram_draftable_target_count"] == 5
    assert row.get("telegram_ab_window") == (None if case == "forced" else ab.tag(first))
    assert len(audience.adaptive_calls) == int(case == "B")
    assert prospect.await_count == int(case == "A")


@pytest.mark.parametrize("source", ["native", "similar"])
async def test_connector_rechecks_assignment_after_lock(env, source):
    e = env
    first, _ = start(e, design(datetime.now(UTC)))
    transport = AsyncMock()
    transport.supports_channel_recommendations = True
    connector = TelegramResearchConnector(transport)
    with ab.dispatch(e.store, first):
        with pytest.raises(ValueError, match="reservation"):
            ab.check_transport(source)
        assert ab.reserve_request(e.store, first, source, datetime.now(UTC))
        assert ab.check_transport(source)
        record_research_flood_wait(e.store, 300)
        with pytest.raises(ValueError, match="paused"):
            if source == "native":
                await connector.discover(query="A test")
            else:
                await connector.recommend_public_channels(seed_entity_id=1234, seed_handle="reading_club")
    transport.discover_public.assert_not_awaited()
    transport.recommend_public_channels.assert_not_awaited()


def test_explicit_version_required_for_stop(env):
    start(env)
    env.settings.partizan_release_sha = ""
    assert ab.manage(env.store, env.settings, action="stop", release="", now=NOW) == "blocked"
    assert not env.store.get(ab.CONTROL, env.project)["stopped"]


@pytest.mark.parametrize("field", ["pending", "counts", "stopped", "reserved", "reserved_cents", "snapshot"])
def test_missing_ledger_never_falls_back_to_unmetered_discovery(env, field):
    e = env
    w, _ = start(e)
    assert ab.reserve_request(e.store, w, "native", NOW)
    raw = deepcopy(e.store.get(ab.CONTROL, e.project))
    if field in ("pending", "counts", "stopped"):
        del raw[field]
    elif field == "snapshot":
        raw["counts"].clear()
        raw["pending"].clear()
    else:
        del raw["counts"][ab.tag(w)][field]
    e.store.put(ab.CONTROL, e.project, raw)
    mandate = GrowthMandateView.model_validate(e.store.get("growth_mandate", e.key))
    with pytest.raises(ValueError):
        ab.begin(e.store, mandate, e.project, NOW, scheduled=True)
    with pytest.raises(ValueError):
        ab.reserve_request(e.store, w, "native", NOW)
    assert e.store.get(ab.CONTROL, e.project) == raw


def test_temporary_mismatch_cannot_be_erased_by_restoring_sender(env):
    e = env
    first, _ = start(e)
    mandate = GrowthMandateView.model_validate(e.store.get("growth_mandate", e.key))
    sender = e.store.get(SENDER, e.project)
    e.store.put(SENDER, e.project, {**sender, "telegram_user_id": 42})
    with pytest.raises(ValueError, match="verified"):
        ab.begin(e.store, mandate, e.project, NOW, scheduled=True)
    e.store.put(SENDER, e.project, sender)
    assert ab.begin(e.store, mandate, e.project, NOW, scheduled=True) == first
    assert e.store.get(ab.CONTROL, e.project)["counts"][ab.tag(first)]["partial"]


def test_inconsistent_reservations_rejected_even_after_serialization(env):
    first, _ = start(env)
    assert ab.reserve_request(env.store, first, "native", NOW)
    trial = ab._read(env.store.get(ab.CONTROL, env.project))
    trial.pending.clear()
    with pytest.raises(ValueError):
        ab._read(ab._pack(trial))


def test_shadow_cannot_start_during_assigned_pair(env, live_shape):  # noqa: F811
    start(env)
    assert _manage(live_shape) == "conflict"


def test_emergency_stop_preserves_broken_record_and_restores_ordinary_work(env):
    e = env
    start(e)
    broken = e.store.get(ab.CONTROL, e.project)
    del broken["counts"]
    e.store.put(ab.CONTROL, e.project, broken)
    assert manage(e, "stop") == "stopped"
    mandate = GrowthMandateView.model_validate(e.store.get("growth_mandate", e.key))
    assert ab.begin(e.store, mandate, e.project, NOW, scheduled=True) is None
    assert e.store.get(ab.CONTROL, e.project) == {**broken, "stopped": True}
