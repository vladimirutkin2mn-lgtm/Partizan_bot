"""Test a legacy sender plus an enrolled, distinct candidate on one synthetic workspace."""
import asyncio
import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from test_telegram_draft_capacity import action as quota_action
from test_telegram_writer_v18 import Recorder
from test_workspace_pool_candidates import seed_candidates
from test_workspace_pool_drafts import seed_pool_plays
from test_workspace_pool_limits import seed_limits
from test_workspace_pool_targets import seed_targets
from test_workspace_telegram_pool_routes import env as route_env  # noqa: F401

from app import workspace_llm_cost_pilot as pilot
from app import workspace_pool_allocation as pool
from app import workspace_pool_drafts as drafts
from app import workspace_telegram_pool_grant as grant
from app.autonomy_service import GrowthMandateService
from app.config import get_settings
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
from app.telegram_draft_capacity import TelegramDraftCapacityError, telegram_draft_capacity
from app.telegram_processed_targets import POOL_DRAFTS
from app.workspace_llm_attribution import scheduled_workspace_llm_work

HEADER = {"X-Partizan-Pool-Allocation": "1"}
AUTH = "customer_telegram_automation_authorization"


@pytest.fixture
def ready(route_env, monkeypatch):  # noqa: F811
    e = route_env
    e.project, e.product, e.owner_id = UUID(e.project_id), UUID(pilot._PRODUCT_ID), UUID(e.owner)
    e.args = e.store, e.settings, e.owner_id, e.project
    now = datetime.now(UTC) - timedelta(seconds=1)
    setup = asyncio.run(seed_candidates(*e.args, e.product, now=now))
    seed_limits(e.store, e.project, e.product, now=now)
    e.store.put("product_intake", str(e.product), {
        "product": {"id": str(e.product), "status": "CONFIRMED", "name": "Demo product"},
    })
    e.rows = seed_targets(e.store, e.project, now=now, publisher_ids=(1001, 1002))
    e.plays = seed_pool_plays(e.store, e.product, e.rows, setup.identity_id)
    e.view = lambda: pool.allocation_view(*e.args)
    e.tick = lambda: asyncio.run(pool.reconcile(e.store, e.settings))
    e.enable = lambda: pool.set_allocation(*e.args, enabled=True)
    e.state = lambda: e.store.get(pool.STATE, e.project_id)
    e.probe = AsyncMock(side_effect=AssertionError("no access probe needed"))
    monkeypatch.setattr(pool, "check_pool_sender", e.probe)
    monkeypatch.setattr(pool, "get_settings", lambda: e.settings)
    return e


def test_no_automatic_work_on_enrollment_or_view_and_no_manual_choice(ready):
    e = ready
    saved = deepcopy(e.store._payloads)
    e.tick()
    assert "allocation" not in e.client.get(e.path).json()
    result = e.client.get(e.path, headers=HEADER)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    view = result.json()["allocation"]
    assert (view["status"], view["one"], view["two"], view["extra"]) == ("ADD_SECOND", 1, 2, 1)
    assert view["draft_only"] and not view["enabled"] and not view["assigned_targets"]
    assert not e.state() and saved == e.store._payloads
    for payload in ({"enabled": 1}, {"enabled": True, "account": "x"}, {"publish": True}):
        assert e.client.post(e.path + "/allocation", json=payload).status_code == 422
    assert e.client.post(e.path + "/allocation", json={"enabled": True},
                         headers={"origin": "https://example.org"}).status_code == 403
    assert not e.probe.called and not e.state()


@pytest.mark.parametrize("primary_joins", [False, True])
def test_owner_to_worker_to_one_private_draft_and_history(ready, monkeypatch, primary_joins):
    e = ready
    old = e.store.get("customer_telegram_connection", e.project_id)
    auth = {**e.store.get(AUTH, e.project_id), "allow_community_joins": primary_joins}
    e.store.put(AUTH, e.project_id, auth)
    path = e.path + "/allocation"
    response = e.client.post(path, json={"enabled": True})
    assert response.status_code == 200 and response.json()["allocation"]["enabled"]
    assert e.state().get("binding") is None
    e.tick()
    assigned = e.state()["binding"]
    e.tick()
    assert assigned == e.state()["binding"] and not e.probe.called
    view = e.client.get(e.path, headers=HEADER).json()["allocation"]
    assert view["status"] == "ASSIGNED" and view["assigned_targets"] == 1
    assert view["last_assignment"]["extra"] == 1 and view["candidate"] == "sender_extra"
    assert "DRAFT_CAPACITY_ONLY" in view["reasons"]
    assert all(s not in json.dumps(view) for s in ("secret", "phone", "native_id", "revision", "t.me/"))
    ids = pool.priority_ids(e.store, e.product)
    [play] = [p for p in e.plays if str(p.id) in ids]
    [other] = [p for p in e.plays if p != play]
    assert pool.draft_assignment(e.store, product_id=e.product, play=other, now=datetime.now(UTC)) is None
    assert pool.draft_assignment(e.store, product_id=e.product, play=play, now=datetime.now(UTC))
    provider = Recorder()
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", False)
    monkeypatch.setattr(drafts, "get_llm_provider", lambda **_: provider)
    data = e.store.get("product_intake", str(e.product))["product"]
    product = SimpleNamespace(id=e.product, status="CONFIRMED", model_dump=lambda mode: data)
    with scheduled_workspace_llm_work(True):
        for expected in ("READY", None):
            assert asyncio.run(drafts.route_pool_draft(
                e.store, product=product, play=play, mandate=GrowthMandateService(e.store).get(e.product),
            )) == expected
    assert len(provider.calls) == 1
    e.tick()
    after = e.view()
    assert after["last_assignment"] == view["last_assignment"]
    assert after["history"][0]["author"] == "sender_extra"
    assert after["status"] == "KEEP_ONE"
    assert e.store.get("customer_telegram_connection", e.project_id) == old
    assert e.store.get(AUTH, e.project_id) == auth
    assert len(e.store.list_namespace(POOL_DRAFTS)) == 1
    for ns in ("telegram_autonomous_join_attempts_v1", "customer_telegram_publish_receipt",
               "distribution_action", "distribution_experiment",
               "customer_growth_balance_service_charges", "profile_bindings_v1"):
        assert not e.store.list_namespace(ns)
    assert e.client.post(path, json={"enabled": False}).json()["allocation"]["enabled"] is False
    assert not e.state() and not e.provider.calls


def test_revoke_does_not_restore_permission_when_reenrolled(ready):
    e = ready
    e.enable()
    e.tick()
    assert grant._manage(e.store, e.settings, "revoke") == "disabled"
    grant._manage(e.store, e.settings, "enable-publish-only")
    assert not e.state() and not e.view()["enabled"]
    assert not pool.priority_ids(e.store, e.product)


@pytest.mark.parametrize("case", ["paused", "limit", "changed", "old", "inactive", "wallet"])
def test_assignment_is_invalidated_before_work(ready, case):
    e = ready
    e.enable()
    e.tick()
    assert e.view()["status"] == "ASSIGNED"
    if case == "old":
        later = datetime.now(UTC) + timedelta(minutes=32)
        before = deepcopy(e.store._payloads)
        view = pool.allocation_view(*e.args, now=later)
        assert view["status"] == "NEED_DATA" and view["unique_targets"] == 0
        assert view["target_observation"] == {"registry_rows": 2, "reasons": {"TARGET_STALE": 2}}
        assert "TARGET_STALE" in view["reasons"] and view["one"] is None and view["two"] is None
        assert not any(pool.draft_assignment(e.store, product_id=e.product, play=p, now=later)
                       for p in e.plays)
        assert e.store._payloads == before and not e.probe.called
        return
    if case == "changed":
        e.store.delete("audience_distribution_map", str(e.product))
    elif case == "inactive":
        e.store.delete("customer_telegram_connection", e.project_id)
    elif case == "wallet":
        e.store.delete("customer_growth_balance_topups", e.project_id)
    else:
        update = {"paused": {"status": "PAUSED"}, "limit": {"max_publishes_per_day": 1}}[case]
        e.store.put(AUTH, e.project_id, {**e.store.get(AUTH, e.project_id), **update})
    assert e.view()["status"] != "ASSIGNED"
    assert not any(pool.draft_assignment(e.store, product_id=e.product, play=p, now=datetime.now(UTC))
                   for p in e.plays)
    e.tick()
    assert not e.state()["binding"] and not e.probe.called


def test_saved_sender_access_expires_before_native_target_and_binding(ready, monkeypatch):
    e = ready
    e.enable()
    e.tick()
    assert e.view()["status"] == "ASSIGNED"
    [play] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
    observed = datetime.fromisoformat(e.rows[0]["native_snapshot"]["source_checked_at"])
    later = observed + timedelta(minutes=16)
    monkeypatch.setattr(pool, "_now", lambda: later)
    before = deepcopy(e.store._payloads)
    view = e.client.get(e.path, headers=HEADER).json()["allocation"]
    assert (view["status"], view["one"], view["two"], view["unique_targets"]) == (
        "NEED_DATA", None, None, 2,
    )
    assert view["target_observation"] == {"registry_rows": 2, "reasons": {"ACCESS_UNVERIFIED": 4}}
    assert not view["assigned_targets"] and not pool.draft_assignment(
        e.store, product_id=e.product, play=play, now=later,
    )
    assert e.store._payloads == before and not e.probe.called
    # No successful observation from the already-authorized probe, no assignment.
    e.probe.side_effect = None
    e.probe.return_value = ()
    e.tick()
    assert not e.state()["binding"] and e.probe.called
    assert not e.store.list_namespace(POOL_DRAFTS)


def test_empty_registry_is_observed_zero_not_unmeasured(ready):
    e = ready
    e.store.clear_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
    before = deepcopy(e.store._payloads)
    view = e.view()
    assert view["status"] == "NEED_DATA" and view["unique_targets"] == 0
    assert view["target_observation"] == {"registry_rows": 0, "reasons": {}}
    assert view["reasons"] == ["NO_FRESH_TARGETS"]
    assert e.store._payloads == before and not e.probe.called


def test_changed_primary_grant_requires_new_draft_assignment(ready):
    e = ready
    e.enable()
    e.tick()
    for change in (
        {"allow_community_joins": True},
        {"authorized_at": datetime.now(UTC).isoformat()},
        {"allow_community_joins": False},
    ):
        previous = e.state()["binding"]["id"]
        e.store.put(AUTH, e.project_id, {**e.store.get(AUTH, e.project_id), **change})
        assert e.view()["status"] == "ADD_SECOND"
        assert not any(pool.draft_assignment(e.store, product_id=e.product, play=p, now=datetime.now(UTC))
                       for p in e.plays)
        e.tick()
        assert e.view()["status"] == "ASSIGNED"
        assert e.state()["binding"]["id"] != previous
    assert not e.probe.called


def test_independent_probes_only_if_useful_and_once_per_observation(ready, monkeypatch):
    e = ready
    e.store.clear_namespace("community_account_access_v1")
    calls = []

    async def observe(store, settings, owner, project, candidate, snapshot, *, now, still_allowed):
        assert still_allowed()
        uid = candidate.identity.native_account_id
        calls.append(uid)
        return tuple(pool.PoolAccess(
            publisher_id=uid, key=t.key, snapshot_id=t.snapshot_id, checked_at=now,
            valid_until=now+timedelta(minutes=10), status="READY",
        ) for t in snapshot.targets)

    monkeypatch.setattr(pool, "check_pool_sender", observe)
    e.enable()
    assert e.view()["status"] == "NEED_DATA" and not calls
    e.tick()
    e.tick()
    assert calls == [1001, 1002] and len(e.state()["checks"]) == 4
    assert e.view()["status"] == "ASSIGNED"


def test_do_not_probe_extra_profile_if_incumbent_covers_project_cap(ready, monkeypatch):
    e = ready
    e.store.put(AUTH, e.project_id, {**e.store.get(AUTH, e.project_id), "max_publishes_per_day": 1})
    assert e.view()["status"] == "KEEP_ONE" and "PROJECT_LIMIT" in e.view()["reasons"]
    e.enable()
    e.tick()
    assert not e.state()["binding"] and not e.probe.called


def _seed_review_only_quota(e, count):
    e.store.put(AUTH, e.project_id, {**e.store.get(AUTH, e.project_id), "max_publishes_per_day": 2})
    now = datetime.now(UTC)
    for _ in range(count):
        quota_action(
            e.store, str(e.product), e.project_id, now=now, age=1, current=False,
            mode="STANDALONE_POST", telegram_group_review_only=True,
        )


def test_shared_quota_prevents_probes_and_invalidates_old_assignment(ready, monkeypatch):
    e = ready
    e.store.put(AUTH, e.project_id, {**e.store.get(AUTH, e.project_id), "max_publishes_per_day": 2})
    e.enable()
    e.tick()
    assert e.view()["status"] == "ASSIGNED"
    [assigned] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
    assert e.state()["binding"]
    _seed_review_only_quota(e, 2)
    e.store.clear_namespace("community_account_access_v1")
    provider = Recorder()
    monkeypatch.setattr(drafts, "get_llm_provider", lambda **_: provider)
    data = e.store.get("product_intake", str(e.product))["product"]
    product = SimpleNamespace(id=e.product, status="CONFIRMED", model_dump=lambda mode: data)

    # The writer already refuses this exact saved project state. The selector
    # must report the same ceiling before probing or assigning any sender.
    with pytest.raises(TelegramDraftCapacityError) as exc, telegram_draft_capacity(
        e.store, e.product, e.project,
    ):
        pytest.fail("The full project must not generate a third draft")
    assert exc.value.reason == "FULL"
    before = deepcopy(e.store._payloads)
    view = e.view()
    assert (view["status"], view["project_remaining"], view["assigned_targets"]) == ("BLOCKED", 0, 0)
    assert "telegram_limit_reached" in view["reasons"] and view["one"] is None and view["two"] is None
    assert view["unique_targets"] is None and view["target_observation"] is None
    assert e.store._payloads == before
    assert pool.draft_assignment(e.store, product_id=e.product, play=assigned, now=datetime.now(UTC)) is None
    with scheduled_workspace_llm_work(True):
        assert asyncio.run(drafts.route_pool_draft(
            e.store, product=product, play=assigned, mandate=GrowthMandateService(e.store).get(e.product),
        )) is None
    e.tick()
    assert not e.state()["binding"] and not e.probe.called and not provider.calls
    assert not pool.priority_ids(e.store, e.product)
    assert not e.store.list_namespace(POOL_DRAFTS)
    for ns in ("customer_telegram_publish_receipt", "telegram_autonomous_join_attempts_v1",
               "customer_growth_balance_service_charges"):
        assert not e.store.list_namespace(ns)


def test_review_only_text_consumes_one_shared_slot_and_one_author_is_enough(ready):
    e = ready
    _seed_review_only_quota(e, 1)
    view = e.view()
    assert (view["status"], view["project_remaining"], view["one"], view["two"]) == ("KEEP_ONE", 1, 1, 1)
    assert "PROJECT_LIMIT" in view["reasons"]
    with telegram_draft_capacity(e.store, e.product, e.project):
        pass
    e.enable()
    e.tick()
    assert not e.state()["binding"] and not e.probe.called


def test_new_review_only_draft_before_lock_cancels_second_author_without_fallback(ready, monkeypatch):
    e = ready
    e.store.put(AUTH, e.project_id, {**e.store.get(AUTH, e.project_id), "max_publishes_per_day": 2})
    e.enable()
    e.tick()
    assert e.view()["status"] == "ASSIGNED"
    [assigned] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
    provider = Recorder()
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", False)
    monkeypatch.setattr(drafts, "get_llm_provider", lambda **_: provider)
    data = e.store.get("product_intake", str(e.product))["product"]
    product = SimpleNamespace(id=e.product, status="CONFIRMED", model_dump=lambda mode: data)

    turns = []

    @contextmanager
    def competing_normal_writer(store, product_id, project_id, **kwargs):
        # The other writer wins between selection and acquisition of the common
        # lock. Persist a real review-only draft, then use the unchanged #752
        # writer lock and capacity computation. The final slot is still free,
        # but a second profile no longer produces incremental coverage.
        turns.append("normal_writer")
        with telegram_draft_capacity(store, product_id, project_id):
            _seed_review_only_quota(e, 1)
        with telegram_draft_capacity(store, product_id, project_id, **kwargs):
            yield

    monkeypatch.setattr(drafts, "telegram_draft_capacity", competing_normal_writer)
    with scheduled_workspace_llm_work(True):
        result = asyncio.run(drafts.route_pool_draft(
            e.store, product=product, play=assigned, mandate=GrowthMandateService(e.store).get(e.product),
        ))
    assert turns == ["normal_writer"] and result == "BLOCKED"
    assert not provider.calls and not e.probe.called and not e.store.list_namespace(POOL_DRAFTS)
    assert (e.view()["status"], e.view()["project_remaining"]) == ("KEEP_ONE", 1)
    assert len(e.store.list_namespace("distribution_action")) == 1
    assert not e.store.list_namespace("customer_telegram_publish_receipt")


def test_unknown_quota_has_no_author_assignment_and_no_access_probe(ready):
    e = ready
    e.store.put("distribution_experiment", str(uuid4()), {
        "id": str(uuid4()), "action_id": str(uuid4()), "product_id": str(e.product), "status": "DRAFT",
    })
    before = deepcopy(e.store._payloads)
    view = e.view()
    assert (view["status"], view["project_remaining"], view["one"], view["two"]) == (
        "BLOCKED", None, None, None,
    )
    assert "telegram_capacity_unknown" in view["reasons"]
    assert view["unique_targets"] is None and view["target_observation"] is None
    assert e.store._payloads == before
    e.enable()
    e.tick()
    assert not e.state()["binding"] and not e.probe.called
    assert not e.store.list_namespace(POOL_DRAFTS)


def test_no_doubling_with_a_shared_discussion_or_unknown_post_outside_current_plan(ready):
    e = ready
    snap = pool._capture(*e.args, datetime.now(UTC), None)
    first, second = snap.posts.targets
    aliased = pool.replace(second, linked_discussion_id=first.linked_discussion_id)
    decision = pool.compare(snap.candidates, pool.replace(snap.posts, targets=(first, aliased)), snap.limits)
    assert decision.status == "KEEP_ONE" and decision.two == 1
    extra = pool.replace(first, url="https://t.me/not_in_plan/111",
                         check_ids=(1002,), access_reasons=("ACCESS_UNVERIFIED",))
    extra = pool.replace(extra, target=pool.replace(first.target, post_id=111))
    posts = pool.replace(snap.posts, targets=(*snap.posts.targets, extra), reasons={"ACCESS_UNVERIFIED": 1})
    filtered, _ = pool._active_plays(e.store, e.product, snap.candidates, posts)
    assert not filtered.reasons and pool.compare(snap.candidates, filtered, snap.limits).two == 2


def test_last_completed_search_counters_do_not_grant_another_sender_access(ready):
    e = ready
    # Sanitized shape of the reviewed pilot search. No handles, IDs or customer content.
    rows = [
        ("CHANNEL_COMMENT", "READY", "PENDING"),
        *(("STANDALONE_POST", "READY", "SENDER_UNAVAILABLE"),)*2,
        ("CHANNEL_COMMENT", "PRECHECK_FAILED", "PRECHECK_FAILED"),
        ("CHANNEL_COMMENT", "NOT_CHECKED", "ACCESS_UNVERIFIED"),
        *(("UNKNOWN", "NOT_CHECKED", "TARGET_UNVERIFIED"),)*3,
    ]
    e.store.put("autonomous_opportunity_refresh", str(e.product), {
        "product_id": str(e.product), "telegram_preflight_project_id": e.project_id,
        "status": "REFRESHED", "telegram_draftable_target_count": 0,
        "last_success_at": datetime.now(UTC).isoformat(),
        "telegram_target_selection": {"total": 8, "partial": False, "targets": [
            {"mode": mode, "handle": None, "access": access, "reason": reason}
            for mode, access, reason in rows
        ]},
    })
    e.store.clear_namespace("telegram_community_registry")
    e.enable()
    e.tick()
    view = e.view()
    assert view["last_search"]["reasons"] == {
        "PENDING": 1, "SENDER_UNAVAILABLE": 2, "PRECHECK_FAILED": 1,
        "ACCESS_UNVERIFIED": 1, "TARGET_UNVERIFIED": 3,
    }
    assert view["status"] == "NEED_DATA" and view["two"] is None
    assert not e.probe.called and not e.state()["binding"]


def test_no_reactivation_after_racing_enrollment_revocation(ready):
    e = ready
    e.enable()
    e.tick()
    # Revoke read an empty state just before the approval transaction won.
    e.store.delete(grant.GRANTS, e.project_id)
    assert e.state()["binding"]
    grant._manage(e.store, e.settings, "enable-publish-only")
    assert e.state() is None and not e.view()["enabled"]


def test_owner_can_cancel_inflight_read_and_competing_tick_does_not_repeat_it(ready, monkeypatch):
    e = ready
    e.store.clear_namespace("community_account_access_v1")
    calls = []

    async def delayed(store, settings, owner, project, candidate, snapshot, *, now, still_allowed):
        calls.append(candidate.identity.native_account_id)
        assert still_allowed() and e.view()["status"] == "CHECKING"
        await pool.reconcile(e.store, e.settings)
        pool.set_allocation(*e.args, enabled=False)
        assert not still_allowed()
        return ()

    monkeypatch.setattr(pool, "check_pool_sender", delayed)
    e.enable()
    e.tick()
    assert calls == [1001] and not e.state() and not e.view()["enabled"]
    assert not e.store.list_namespace(POOL_DRAFTS)
