"""Budget-only Telegram rehearsal. Isolated wallet, reviewed fixtures, fake transport."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from test_customer_growth_plan import _assert_no_effect, _forbid_external_calls, _save_body
from test_customer_growth_plan import make_owner as make_owner
from test_project_profile_allocation import CANDIDATES, COMMUNITY, CONFIG, REQ, _pool_account, _preview
from test_project_profile_execution import Adapter
from test_project_profile_lifecycle import activate, close, review, seed
from test_project_profile_renewal import _bind, _publish, _save
from test_project_profile_strategy import _spec

from app.account_pool_store import SESSION_NAMESPACE
from app.account_pool_telegram import parse_telegram_applications
from app.autonomy_schemas import GrowthMandateUpsertRequest
from app.autonomy_service import GrowthMandateService
from app.community_catalog import CommunityCatalog, FactAttributes, FitAssessment, FitContext
from app.community_targets import AccountIdentity, CommunityTargets
from app.config import get_settings
from app.customer_growth_plan_routes import GrowthPlanInput, _calculate, _current_view
from app.growth_balance import GROWTH_BALANCE_TOPUP_NAMESPACE
from app.project_growth_plan_store import GrowthPlanVersionStore
from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE, ProjectGrowthSnapshotService
from app.project_profile_allocation import CAPACITY_NAMESPACE
from app.project_profile_assignments import ProfileAssignments
from app.project_profile_execution import CHARGES, HOLDS, OPERATIONS, RECEIPTS, ProfileExecution
from app.project_profile_lifecycle import LifecycleError, ProfileLifecycle
from app.project_profile_strategy import (
    STRATEGY_VERSIONS,
    StrategyConflict,
    StrategyVersionStore,
    resolve_strategy_context,
)

REQUEST = {"days": 30, "budget_usd": "6"}


def _budget_inputs(owner):
    project = owner.store.get("customer_acquisition_projects", owner.project_id)
    start = datetime.now(UTC) - timedelta(minutes=1)
    owner.store.put("customer_telegram_connection", owner.project_id, {
        "project_id": owner.project_id, "status": "ACTIVE", "telegram_user_id": 1234,
        "connected_at": start.isoformat(), "last_verified_at": start.isoformat(),
    })
    owner.store.put("customer_telegram_automation_authorization", owner.project_id, {
        "project_id": owner.project_id, "status": "ENABLED", "max_publishes_per_day": 2,
        "authorized_at": start.isoformat(),
    })
    owner.store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, uuid4().hex, {
        "project_id": owner.project_id, "state": "PAID", "amount_cents": 600,
    })
    snapshot = ProjectGrowthSnapshotService(owner.store).capture(project, days=30, now=start)
    segment = str(uuid4())
    owner.store.put("icp_generation", owner.product_id, {
        "product_id": owner.product_id, "product_revision_id": snapshot.product_revision,
        "icps": [{"id": segment, "product_id": owner.product_id, "title": "Developers"}],
    })
    # P2 only knows the approved client channel. No goal, test key or conversion
    # estimate exists. P5 will independently verify both pool profiles below.
    owner.store.put(PLANNING_EVIDENCE_NAMESPACE, owner.project_id, {
        "project_id": owner.project_id, "product_id": owner.product_id,
        "product_revision": snapshot.product_revision,
        "telegram_connection_revision": snapshot.telegram_connection_revision,
        "telegram_authorization_revision": snapshot.telegram_authorization_revision,
        "approved": True, "mechanism": "TELEGRAM_COMMUNITY", "days": 30,
        "observed_at": start.isoformat(), "horizon_start": start.isoformat(),
        "horizon_end": (start + timedelta(days=30)).isoformat(),
        "valid_until": (start + timedelta(days=3)).isoformat(),
        "tariff": {
            "source": "verified_customer_tariff", "revision": "cost_v1", "all_in_confirmed": True,
            "fixed_cost_usd": "0", "price_per_action_usd": "2", "free_tariff_allowed": False,
        },
        "capacity": {
            "source": "verified_compatible_schedule", "revision": "calendar_v1",
            "available_profiles": 1, "actions_per_profile_day": 2, "project_limit": 60,
            "unique_targets": 3, "profile_capacities": [0, 3],
        },
    })
    return project, segment


def _check_quote(quote):
    assert quote["status"] == "tracking_required" and quote["goal_event"] is None
    selected = quote["selected"]
    assert selected["actions"] == 3 and selected["spend_usd"] == "6"
    assert selected["expected_customers"] is selected["cac_usd"] is None
    assert not quote["execution_authorized"]


def _recheck_day_two(store, project, ctx, now):
    # Reread the original plan. Neither a new P2 version nor another
    # customer approval is needed solely because its own fees settled.
    snapshot = ProjectGrowthSnapshotService(store).capture(project, days=30, now=now)
    assert snapshot.wallet.used_usd == 4 and snapshot.wallet.spendable_usd == 2
    quote, diagnostics = _calculate(snapshot, GrowthPlanInput(**REQUEST))
    assert quote["selected"]["actions"] == 1 and quote["selected"]["spend_usd"] == "2"
    assert quote["selected"]["expected_customers"] is quote["selected"]["cac_usd"] is None
    assert "prior_placements_reserved" in diagnostics and "wallet_spendable_shortfall" not in diagnostics
    larger, _ = _calculate(snapshot, GrowthPlanInput(days=30, budget_usd="60"))
    assert larger["selected"]["actions"] == 1  # extra money does not create new unique targets
    saved = GrowthPlanVersionStore(store).get_current(ctx.project_id, ctx.product_id)
    assert saved["revision"] == 1 and saved["id"] == ctx.plan_id
    _check_quote(saved["payload"]["quote"])
    assert not _current_view(
        saved, snapshot=snapshot, request=GrowthPlanInput(**REQUEST), store=store, project=project, now=now,
    )["stale"]
    # A genuine funding change or repricing is not a settlement of this plan.
    extra = str(uuid4())
    store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, extra, {
        "project_id": ctx.project_id, "state": "PAID", "amount_cents": 200,
    })
    with pytest.raises(StrategyConflict, match="GROWTH_PLAN_STALE"):
        resolve_strategy_context(store, ctx.project_id, ctx.segment_id, now=now)
    store.delete(GROWTH_BALANCE_TOPUP_NAMESPACE, extra)
    evidence = store.get(PLANNING_EVIDENCE_NAMESPACE, ctx.project_id)
    store.put(PLANNING_EVIDENCE_NAMESPACE, ctx.project_id, {
        **evidence, "tariff": {**evidence["tariff"], "revision": "changed"},
    })
    with pytest.raises(StrategyConflict, match="GROWTH_PLAN_STALE"):
        resolve_strategy_context(store, ctx.project_id, ctx.segment_id, now=now)
    store.put(PLANNING_EVIDENCE_NAMESPACE, ctx.project_id, evidence)
    assert resolve_strategy_context(store, ctx.project_id, ctx.segment_id, now=now) == ctx


def _pause_and_resume(lifecycle, project, now):
    paused = lifecycle.pause(
        project, reason="TELEGRAM", expected_scope_revision=lifecycle.scope(project)["revision"], now=now,
    )
    assert all(b.status == "PAUSED" for b in lifecycle.assignments.list_project(project))

    def resume():
        lifecycle.resume(
            project, reason="TELEGRAM", expected_scope_revision=paused["revision"],
            review=review(lifecycle, project, now), now=now,
        )

    receipt_id = lifecycle.store.list_namespace(OPERATIONS)[0]["last_receipt_id"]
    receipt = lifecycle.store.get(RECEIPTS, receipt_id)
    lifecycle.store.delete(RECEIPTS, receipt_id)
    with pytest.raises(LifecycleError, match="strategy_or_plan_stale"):
        resume()
    lifecycle.store.put(RECEIPTS, receipt_id, receipt)
    row = lifecycle.store.get(CAPACITY_NAMESPACE, project)
    lifecycle.store.put(CAPACITY_NAMESPACE, project, {**row, "approved": False})
    with pytest.raises(LifecycleError, match="allocation_review_required"):
        resume()
    lifecycle.store.put(CAPACITY_NAMESPACE, project, row)
    resume()
    return {b.account_id: b for b in lifecycle.assignments.list_project(project)}


def _capacity(store, ctx, strategy, accounts, now, day):
    expiry = now + timedelta(minutes=20)
    rows = []
    for index, (account, session) in enumerate(accounts):
        native = 520001 + index
        store.put(SESSION_NAMESPACE, session, {
            **store.get(SESSION_NAMESPACE, session), "last_checked_at": now.isoformat(), "revision": day,
        })
        rows.append({
            "account_id": account, "native_id": native, "account_revision": 0, "session_revision": day,
            "languages": ["en"], "markets": ["US"],
            "slots": [(now + timedelta(minutes=5 + index)).isoformat()],
        })
        # Old targets are still writable on day two. Only history rules out
        # publishing to either of them again.
        for candidate in CANDIDATES[:day + 1]:
            CommunityTargets(store).record_access(
                AccountIdentity(native), candidate, read_state="ALLOWED", write_state="ALLOWED",
                checked_at=now, expires_at=expiry,
                expected_revision=int(day == 2 and candidate in CANDIDATES[:2]),
            )
    store.put(CAPACITY_NAMESPACE, ctx.project_id, {
        **{key: getattr(ctx, key) for key in (
            "project_id", "product_id", "product_revision", "segment_id", "segment_revision",
            "plan_id", "plan_revision", "input_digest",
        )},
        "strategy_id": strategy.strategy_id, "strategy_revision": strategy.revision,
        "approved": True, "revision": day, "reviewed_by": str(uuid4()), "accounts": rows,
        "observed_at": now.isoformat(), "valid_until": expiry.isoformat(),
        "community_limits": {COMMUNITY.key: 3},
    })


@pytest.mark.parametrize("keep_profile", [True, False])
def test_untracked_budget_two_profiles_retry_and_next_day(make_owner, monkeypatch, keep_profile):
    owner = make_owner(goal=False)
    store = owner.store
    _forbid_external_calls(monkeypatch)
    monkeypatch.setattr(get_settings(), "partizan_telegram_execution_fee_usd", 2.0)
    project, segment = _budget_inputs(owner)
    initial = owner.preview(REQUEST)
    _check_quote(initial["quote"])
    assert not store.list_namespace(STRATEGY_VERSIONS)
    saved = _assert_no_effect(owner.save(_save_body(initial, request=REQUEST)))
    assert saved["current_version"]["quote"] == initial["quote"]
    assert not store.list_namespace(OPERATIONS) and not store.list_namespace(HOLDS)
    start = datetime.now(UTC)
    end = start + timedelta(days=2)
    ctx = resolve_strategy_context(store, owner.project_id, segment, now=start, expected_plan_revision=1)
    assert ctx.goal_revision is ctx.goal_event is None
    catalog = CommunityCatalog(store)
    catalog.set_permission(
        "fixture", source_revision="v1", source_kind="SYNTHETIC", scope="GLOBAL",
        project_id=None, purposes=("STORE", "REUSE"), basis_id="fixture",
        expires_at=end, expected_revision=0, now=start,
    )
    facts = catalog.put_facts(
        COMMUNITY, project_id=ctx.project_id, source_id="fixture", source_revision="v1",
        attributes=FactAttributes(languages=("en",), markets=("US",)), method="fixture_v1",
        verified_at=start, expires_at=end, expected_revision=0, now=start,
    )
    catalog.record_fit(
        FitContext(ctx.project_id, ctx.product_id, ctx.product_revision, segment, ctx.segment_revision,
                   COMMUNITY, facts.revision),
        method="fixture_v1", assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True, ttl=timedelta(days=2), expected_revision=0, now=start,
    )
    strategy = StrategyVersionStore(store).save_reviewed(
        ctx, _spec(
            method="fixture_v1", filters=facts.attributes, event_path="Publish an approved comment",
            success_criterion="Confirmed publications", max_test_spend_usd=Decimal("6"),
            max_placements=3, valid_until=end,
        ), expected_revision=0, idempotency_key="review", now=start,
    )
    GrowthMandateService(store).upsert(UUID(ctx.product_id), GrowthMandateUpsertRequest(
        total_budget_cap=6, max_autonomous_spend_per_experiment=2, max_autonomous_spend_per_day=4,
        allowed_platforms=["TELEGRAM"], allowed_actions=["COMMENT"], autonomous_prepare=True,
    ))
    accounts = [_pool_account(store, native) for native in (520001, 520002)]
    assignments = ProfileAssignments(store, parse_telegram_applications(CONFIG))
    lifecycle = ProfileLifecycle(assignments)
    adapter = Adapter()
    actions = []
    retained = None
    for day, now in enumerate((start, start + timedelta(days=1, minutes=3)), 1):
        if day == 2:
            _recheck_day_two(store, project, ctx, now)
            assert StrategyVersionStore(store).select(ctx, REQ, now=now).version == strategy
        _capacity(store, ctx, strategy, accounts, now, day)
        preview = _preview(store, ctx, now=now)
        assert preview["quote_status"] == "tracking_required"
        assert preview["selected_profiles"] == (2 if day == 1 else 1)
        assert all(row["expected_customers"] is None for row in preview["options"])
        if retained:
            # Simulate a concurrent profile edit after the operator preview.
            from app.project_profile_synthetic import SYNTHETIC_PROFILES
            profile = store.get(SYNTHETIC_PROFILES, retained.identity.key)
            store.put(SYNTHETIC_PROFILES, retained.identity.key, {
                **profile, "revision": profile["revision"] + 1,
            })
            with pytest.raises(ValueError, match="ALLOCATION_REVIEW_IN_USE"):
                _save(store, ctx, day - 1, now=now)
            assert assignments.list_project(ctx.project_id) == (retained,)
            store.put(SYNTHETIC_PROFILES, retained.identity.key, profile)
        decision = _save(store, ctx, day - 1, now=now)
        assert decision["carried_fee_micros"] == (0 if day == 1 else 4_000_000)
        assert decision["selected_spend_usd"] == ("4" if day == 1 else "2")
        bindings = {b.account_id: b for b in assignments.list_project(ctx.project_id)}
        if retained:
            assert list(bindings) == decision["eligible_account_ids"] == [retained.account_id]
            kept = bindings[retained.account_id]
            assert kept.id == retained.id and kept.generation == retained.generation
            assert kept.allocation_revision == 2 and kept.revision == retained.revision + 1
            assert kept.status == "ACTIVE"
            with pytest.raises(LifecycleError, match="binding_revision_changed"):
                close(lifecycle, retained, now=now)
        for account in decision["eligible_account_ids"]:
            if account in bindings:
                continue
            b = _bind(assignments, ctx, strategy, account, now)
            if day == 1:
                seed(lifecycle, b)
            bindings[account] = activate(lifecycle, b, now=now)
        service = ProfileExecution(assignments)
        for slot in sorted(decision["slots"], key=lambda item: item["at"]):
            b = bindings[slot["account_id"]]
            intent = _publish(service, b, slot, now, len(actions) + 1, adapter)
            actions.append(intent)
            now = intent.slot_at
            if len(actions) == 1:
                bindings = _pause_and_resume(lifecycle, ctx.project_id, now)
                assert all(b.status == "ACTIVE" for b in bindings.values())
        for b in bindings.values():
            if keep_profile and day == 1 and b.account_id == accounts[0][0]:
                retained = b
                continue
            assert close(lifecycle, b, now=now).status == "CLOSED"

    assert len(actions) == 3 and len({a.candidate.key for a in actions}) == 3
    assert actions[0].binding_id != actions[1].binding_id
    if keep_profile:
        assert actions[2].generation == retained.generation
    else:
        assert actions[2].generation not in {a.generation for a in actions[:2]}
    restarted = ProfileExecution(assignments)
    for action in actions:
        original = restarted.get(ctx.project_id, action.action_id)
        assert original["goal_revision"] is None
        assert restarted.dispatch(
            ctx.project_id, action.action_id, content=action.content, adapter=adapter, now=now,
        ) == original
    report = restarted.report(ctx.project_id)
    assert adapter.calls == report["confirmed_placements"] == len(store.list_namespace(CHARGES)) == 3
    assert report["revenue_micros"] == 6_000_000 and report["customer_held_micros"] == 0
    snapshot = ProjectGrowthSnapshotService(store).capture(project, days=30, now=now)
    exhausted, _ = _calculate(snapshot, GrowthPlanInput(**REQUEST))
    assert exhausted["selected"]["actions"] == 0 and exhausted["selected"]["spend_usd"] == "0"
    assert GrowthPlanVersionStore(store).get_current(ctx.project_id, ctx.product_id)["revision"] == 1
    assert snapshot.wallet.used_usd == 6 and snapshot.wallet.spendable_usd == 0
    assert snapshot.facts.goal_count is snapshot.facts.conversion_source is None
    for namespace in ("customer_results_connection", "distribution_event_ingestion_key",
                      "customer_results_connection_test"):
        assert not store.list_namespace(namespace)
