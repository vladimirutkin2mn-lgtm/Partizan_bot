"""P8 handoff §10: offline cross-stage acceptance, exclusively synthetic inputs.

Use real service boundaries and the same backing store throughout. Existing
P1-P7 component tests (including disposable PostgreSQL races) remain required.
No real provider, credentials, customer data, or live runtime store is used.
"""

import json
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from test_account_pool_login import (
    API_HASH,
    READY_SESSION,
    SYNTHETIC_PHONE_1,
    SYNTHETIC_PHONE_2,
    assert_secretless,
)
from test_account_pool_login import pool as pool
from test_community_catalog_legacy_audit import _row
from test_project_profile_allocation import CANDIDATES, COMMUNITY, END, NOW, _save_scope
from test_project_profile_execution import Adapter
from test_project_profile_lifecycle import activate, draft, journal, seed, step

from app.account_pool_store import SESSION_NAMESPACE
from app.account_pool_telegram import AuthorizedSession, VerifiedIdentity
from app.autonomy_schemas import GrowthMandateUpsertRequest
from app.autonomy_service import GrowthMandateService
from app.community_catalog import CatalogError, CommunityCatalog, FactAttributes, FitAssessment, FitContext
from app.community_catalog_legacy_audit import audit_legacy_coverage
from app.community_targets import ACCESS_NAMESPACE, AccountIdentity, CommunityTargets
from app.config import Settings, get_settings
from app.growth_balance import GROWTH_BALANCE_TOPUP_NAMESPACE, GrowthBalanceService
from app.project_growth_planner import MeasurementStatus, PlanningRequest, PlanningSnapshot, plan
from app.project_profile_allocation import (
    CAPACITY_NAMESPACE,
    preview_profile_allocation,
    save_reviewed_allocation,
)
from app.project_profile_assignments import AssignmentError, ProfileAssignments
from app.project_profile_execution import (
    ActionIntent,
    ExecutionPolicy,
    ProfileExecution,
    SyntheticReceipt,
)
from app.project_profile_lifecycle import ProfileLifecycle
from app.project_profile_strategy import StrategyRequirement, StrategyVersionStore, resolve_strategy_plan

REQUIREMENT = StrategyRequirement("en", "US", ("COMMENT", "DISCUSSION"))


def test_handoff_economics_one_two_three_same_inputs():
    request = PlanningRequest(days=30, goal_event="BOT_START", budget_usd="120", target_customers=12)
    snapshot = PlanningSnapshot(3, 1, 40, 90, "0", "2", "0.2", MeasurementStatus.RELIABLE)
    quote = plan(request, snapshot)
    assert quote.selected.profiles == 2
    assert [row.actions for row in quote.options] == [0, 30, 40, 40]
    assert [row.expected_customers for row in quote.options] == [0, 6, 8, 8]
    assert quote.selected.spend_usd == 80 and quote.selected.unspent_usd == 40
    assert quote.selected.goal_gap == 4 and not quote.execution_authorized


def _settings():
    return Settings(
        _env_file=None,
        account_pool_enabled=True,
        account_pool_telegram_applications=SecretStr(
            json.dumps(
                {
                    "primary": {"api_id": 12345, "api_hash": API_HASH, "roles": ["PUBLISH", "SEARCH"]},
                }
            )
        ),
    )


def _reviewed_scope(store, accounts, settings, *, candidates=CANDIDATES, now=NOW, slot_minutes=(5, 10)):
    """Actual P2 capture/version and P5 allocator, no injected allocation decision."""
    ctx, version = _save_scope(store)
    community = candidates[0].community
    catalog = CommunityCatalog(store)
    source = uuid4().hex
    catalog.set_permission(
        source,
        source_revision="v1",
        source_kind="SYNTHETIC",
        scope="GLOBAL",
        purposes=("STORE", "REUSE"),
        basis_id="p8_fixture",
        expires_at=END,
        expected_revision=0,
        now=NOW,
    )
    facts = catalog.put_facts(
        community,
        project_id=ctx.project_id,
        source_id=source,
        source_revision="v1",
        attributes=FactAttributes(languages=("en",), markets=("US",)),
        method="fixture_v1",
        verified_at=NOW,
        expires_at=END,
        expected_revision=0,
        now=NOW,
    )
    catalog.record_fit(
        FitContext(
            ctx.project_id,
            ctx.product_id,
            ctx.product_revision,
            ctx.segment_id,
            ctx.segment_revision,
            community,
            facts.revision,
        ),
        method=version.spec.method,
        assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True,
        ttl=timedelta(minutes=20),
        expected_revision=0,
        now=NOW,
    )
    targets = CommunityTargets(store)
    rows = []
    for index, account in enumerate(accounts):
        native = account["native_id"]
        session = store.get(SESSION_NAMESPACE, account["session_ids"]["PUBLISH"])
        for candidate in candidates[:2] if index == 0 else candidates[-2:]:
            if store.get(ACCESS_NAMESPACE, targets._access_key(AccountIdentity(native), candidate)):
                continue
            targets.record_access(
                AccountIdentity(native),
                candidate,
                read_state="ALLOWED",
                write_state="ALLOWED",
                checked_at=NOW,
                expires_at=END,
                expected_revision=0,
            )
        rows.append(
            {
                "account_id": account["id"],
                "native_id": native,
                "account_revision": account["revision"],
                "session_revision": session["revision"],
                "languages": ["en"],
                "markets": ["US"],
                "slots": [(NOW + timedelta(minutes=m)).isoformat() for m in slot_minutes],
            }
        )
    store.put(
        CAPACITY_NAMESPACE,
        ctx.project_id,
        {
            **{
                key: getattr(ctx, key)
                for key in (
                    "project_id",
                    "product_id",
                    "product_revision",
                    "segment_id",
                    "segment_revision",
                    "goal_revision",
                    "plan_id",
                    "plan_revision",
                    "input_digest",
                )
            },
            "strategy_id": version.strategy_id,
            "strategy_revision": version.revision,
            "approved": True,
            "revision": 1,
            "reviewed_by": str(uuid4()),
            "observed_at": NOW.isoformat(),
            "valid_until": END.isoformat(),
            "accounts": rows,
            "community_limits": {community.key: 3},
        },
    )
    args = dict(
        project_id=UUID(ctx.project_id),
        expected_plan_revision=ctx.plan_revision,
        segment_id=UUID(ctx.segment_id),
        requirement=REQUIREMENT,
        candidates=candidates,
        now=now,
    )
    snapshot = deepcopy(store._payloads)
    _, legacy, scenario = resolve_strategy_plan(store, ctx.project_id, ctx.segment_id, now=now)
    baseline = plan(
        PlanningRequest(
            days=scenario["days"],
            goal_event=ctx.goal_event,
            budget_usd=scenario["budget_usd"],
            target_customers=scenario["target_customers"],
        ),
        legacy.planning,
    )
    assert baseline.selected.actions == 1
    assert str(baseline.selected.expected_customers) == "0.5"
    preview = preview_profile_allocation(store, settings, **args)
    assert preview_profile_allocation(store, settings, **args) == preview
    assert store._payloads == snapshot
    assert preview["evaluated"] == preview["paid_searches"] == 0
    assert not preview["execution_authorized"]
    assert int(preview["options"][-1]["capacity"]) > baseline.selected.actions
    disabled = settings.model_copy(update={"account_pool_enabled": False})
    assert preview_profile_allocation(store, disabled, **args)["status"] == "POOL_DISABLED"
    assert store._payloads == snapshot
    decision = save_reviewed_allocation(
        store,
        settings,
        expected_revision=0,
        expected_snapshot_hash=preview["snapshot_hash"],
        reviewer_id=uuid4(),
        **args,
    )
    return ctx, version, preview, decision


def _bind(assignments, ctx, version, account, *, now=NOW):
    return assignments.assign(
        ctx,
        strategy_id=version.strategy_id,
        strategy_revision=version.revision,
        requirement=REQUIREMENT,
        account_id=account["id"],
        role="PUBLISH",
        expected_revision=0,
        request_id=uuid4(),
        now=now,
    )


def _wallet(store, project):
    return GrowthBalanceService(store).summary(UUID(project), 0)


async def test_p3_to_p7_two_connected_accounts_reviewed_allocation_and_rollback(pool, monkeypatch):
    # First account retains its independent SEARCH session when the second logs in.
    pool.provider.code_result = AuthorizedSession(READY_SESSION, 101, "fixture_first")
    pool.clock.now = NOW - timedelta(minutes=2)
    first = await pool.connect(SYNTHETIC_PHONE_1)
    prior_publish = deepcopy(pool.store.get_session(first["session_id"]))
    pool.clock.now = NOW
    search = await pool.connect(SYNTHETIC_PHONE_1, "SEARCH")
    store = pool.runtime
    prior_search = deepcopy(pool.store.get_session(search["session_id"]))
    assert search["session_id"] != first["session_id"]
    assert pool.store.get_session(first["session_id"]) == prior_publish
    app = pool.applications["primary"]
    text = f"{SYNTHETIC_PHONE_2}\n{SYNTHETIC_PHONE_2}"
    preview = pool.store.import_preview(text, app.name, "PUBLISH", application_revision=app.revision)
    assert preview["new_count"] == preview["duplicate_count"] == 1
    imported = pool.store.import_confirm(
        text,
        app.name,
        "PUBLISH",
        preview["preview_hash"],
        uuid4().hex,
        application_revision=app.revision,
    )
    second_intake = pool.store.intake_view(pool.store.get_intake(imported["imported_intake_ids"][0]))
    pool.provider.code_result = AuthorizedSession(READY_SESSION, 102, None)
    second = await pool.code(await pool.begin(second_intake, key="second"))
    assert second["status"] == "AUTHORIZED"
    account = pool.store.get_account(second["account_id"])
    assert account["status"] == "NEEDS_SETUP"
    pool.provider.check_result = VerifiedIdentity(102, "fixture_second")
    session = pool.store.get_session(second["session_id"])
    await pool.service.recheck(session["id"], session["revision"])
    assert pool.store.get_account(second["account_id"])["status"] == "AUTHORIZED"
    assert pool.store.get_session(search["session_id"]) == prior_search
    assert pool.store.get_session(first["session_id"]) == prior_publish
    assert pool.provider.calls == Counter(start=3, code=3, check=1)
    assert_secretless(pool, first, search, second)
    accounts = tuple(pool.store.get_account(item["account_id"]) for item in (first, second))

    # The reviewed historical price is $2; override only the fake test's fee.
    monkeypatch.setattr(get_settings(), "partizan_telegram_execution_fee_usd", 2.0)
    ctx, version, quote, decision = _reviewed_scope(store, accounts, _settings())
    assert [row["capacity"] for row in quote["options"]] == [0, 2, 3]
    assert quote["selected_profiles"] == 2 and decision["selected_actions"] == 3
    assert decision["selected_spend_usd"] == "6"
    assert len({slot["target_key"] for slot in decision["slots"]}) == 3
    assert StrategyVersionStore(store).select(ctx, REQUIREMENT, now=NOW).version == version

    # Legacy audit is count-only, uses saved typed fixtures, and never imports.
    _row(store, ctx.product_id, "legacy-p8", COMMUNITY.peer_id, kind="CHANNEL")
    before = deepcopy(store._payloads)
    audit = audit_legacy_coverage(store, project_id=UUID(ctx.project_id), now=NOW)
    assert audit["registry_rows"] == audit["global_reuse_ready_peers"] == 1
    assert audit["legacy_rows_auto_migrated"] == 0
    assert store._payloads == before
    with pytest.raises(CatalogError, match="source_not_supported"):
        CommunityCatalog(store).set_permission(
            "unapproved_source",
            source_revision="v1",
            source_kind="TELEGRAM",
            scope="GLOBAL",
            purposes=("STORE", "REUSE", "LLM"),
            basis_id="fixture",
            expires_at=END,
            expected_revision=0,
            now=NOW,
        )
    assert store._payloads == before

    assignments = ProfileAssignments(store, pool.applications)
    lifecycle = ProfileLifecycle(assignments)
    bindings = {}
    for account in accounts:
        initial = _bind(assignments, ctx, version, account)
        seed(lifecycle, initial)
        bindings[account["id"]] = activate(lifecycle, initial)
    store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        str(uuid4()),
        {
            "project_id": ctx.project_id,
            "state": "PAID",
            "amount_cents": 600,
        },
    )
    GrowthMandateService(store).upsert(
        UUID(ctx.product_id),
        GrowthMandateUpsertRequest(
            total_budget_cap=6,
            max_autonomous_spend_per_experiment=2,
            max_autonomous_spend_per_day=6,
            allowed_platforms=["TELEGRAM"],
            allowed_actions=["COMMENT", "REPLY"],
            autonomous_prepare=True,
        ),
    )
    service = ProfileExecution(assignments)
    service.configure(
        ExecutionPolicy(
            project_id=ctx.project_id,
            product_id=ctx.product_id,
            plan_revision=1,
            reviewer_id=str(uuid4()),
            valid_until=END,
            max_internal_micros=10000,
            max_daily_internal_micros=10000,
            min_margin_micros=0,
            max_test_loss_micros=3000,
            cost_caps={"PUBLISH": 200},
        ),
        now=NOW,
    )

    def event(slot):
        b = bindings[slot["account_id"]]
        candidate = next(c for c in CANDIDATES if c.key == slot["candidate_key"])
        return ActionIntent(
            b.project_id,
            b.id,
            b.generation,
            b.revision,
            str(uuid4()),
            "PUBLISH",
            "MANUAL",
            "Synthetic approved material",
            candidate,
            datetime.fromisoformat(slot["at"]),
        )

    # Two planned targets on the same long-lived profile; another profile handles
    # the remaining target. Order by exact slots, then test a restart.
    intents = [event(slot) for slot in sorted(decision["slots"], key=lambda s: s["at"])]
    assert len({i.binding_id for i in intents}) == 2
    adapter = Adapter()
    counts = Counter(i.binding_id for i in intents)
    common = next(key for key, n in counts.items() if n == 2)
    first_action, pending = [i for i in intents if i.binding_id == common]
    cancelled = next(i for i in intents if i.binding_id != common)
    # Exact slot and author are both required; a competing author cannot claim
    # a target already scheduled for a different profile.
    wrong = replace(cancelled, action_id=str(uuid4()), candidate=first_action.candidate)
    with pytest.raises(AssignmentError, match="slot_not_selected|target_unavailable"):
        service.approve(wrong, reviewer_id=uuid4(), now=NOW, valid_until=END)
    service.approve(first_action, reviewer_id=uuid4(), now=NOW, valid_until=END)
    service.reserve(first_action.project_id, first_action.action_id, content=first_action.content, now=NOW)
    assert _wallet(store, ctx.project_id).reserved_usd == 2
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "partizan_telegram_execution_fee_usd", 2.1)
        with pytest.raises(ValueError, match="approval_stale|strategy_or_plan_stale"):
            service.dispatch(
                first_action.project_id,
                first_action.action_id,
                content=first_action.content,
                adapter=adapter,
                now=first_action.slot_at,
            )
        assert adapter.calls == 0
        assert _wallet(store, ctx.project_id).reserved_usd == 2
    result = service.dispatch(
        first_action.project_id,
        first_action.action_id,
        content=first_action.content,
        adapter=adapter,
        now=first_action.slot_at,
    )
    assert result["status"] == "CONFIRMED"
    service = ProfileExecution(ProfileAssignments(store, pool.applications))
    assert (
        service.dispatch(
            first_action.project_id,
            first_action.action_id,
            content=first_action.content,
            adapter=adapter,
            now=first_action.slot_at,
        )
        == result
    )
    assert adapter.calls == 1 and _wallet(store, ctx.project_id).execution_fee_usd == 2
    service.approve(cancelled, reviewer_id=uuid4(), now=NOW, valid_until=END)
    service.reserve(cancelled.project_id, cancelled.action_id, content=cancelled.content, now=NOW)
    service.approve(pending, reviewer_id=uuid4(), now=NOW, valid_until=END)
    service.reserve(pending.project_id, pending.action_id, content=pending.content, now=NOW)
    # Unknown outcome cannot be released during rollback; late receipt still
    # settles the original generation exactly once when the channel is off.
    unknown_adapter = Adapter("UNKNOWN", 100)
    unknown = service.dispatch(
        pending.project_id,
        pending.action_id,
        content=pending.content,
        adapter=unknown_adapter,
        now=pending.slot_at,
    )
    assert unknown["status"] == "UNKNOWN"
    lifecycle.disable_channel(
        ctx.project_id,
        expected_scope_revision=lifecycle.scope(ctx.project_id)["revision"],
        now=pending.slot_at,
    )
    assert _wallet(store, ctx.project_id).reserved_usd == 2
    assert service.get(cancelled.project_id, cancelled.action_id)["status"] == "CANCELLED"
    assert (
        service.dispatch(
            cancelled.project_id,
            cancelled.action_id,
            content=cancelled.content,
            adapter=adapter,
            now=pending.slot_at,
        )["status"]
        == "CANCELLED"
    )
    assert adapter.calls == 1
    assert (
        service.dispatch(
            pending.project_id,
            pending.action_id,
            content=pending.content,
            adapter=unknown_adapter,
            now=pending.slot_at,
        )
        == unknown
    )
    assert unknown_adapter.calls == 1
    quarantined = next(b for b in assignments.list_project(ctx.project_id) if b.id == pending.binding_id)
    assert quarantined.status == "QUARANTINED"
    with pytest.raises(AssignmentError, match="quarantine_unresolved"):
        step(lifecycle, "retry_release", quarantined, reviewer_id=uuid4(), now=pending.slot_at)
    assert service.get(str(uuid4()), pending.action_id) is None
    receipt = SyntheticReceipt(
        str(uuid4()), pending.project_id, pending.action_id, pending.generation, "CONFIRMED", 100
    )
    confirmed = service.reconcile(receipt, now=pending.slot_at, reviewer_id=uuid4())
    assert service.reconcile(receipt, now=pending.slot_at) == confirmed
    report = service.report(ctx.project_id)
    assert report["confirmed_placements"] == 2
    assert report["revenue_micros"] == 4_000_000
    assert report["internal_actual_micros"] == 200
    assert report["margin_micros"] == 3_999_800
    assert report["customer_held_micros"] == report["pending_reconciliation"] == 0
    assert _wallet(store, ctx.project_id).execution_fee_usd == 4

    # Prove neutral readback and old attribution survive reassignment.
    tokens = {}
    for active in bindings.values():
        token = journal(store, active)["token"]
        tokens[active.id] = token
        current = next(b for b in assignments.list_project(ctx.project_id) if b.id == active.id)
        if current.status == "QUARANTINED":
            current = step(lifecycle, "retry_release", current, reviewer_id=uuid4(), now=pending.slot_at)
        cleaned = step(lifecycle, "cleanup", current, now=pending.slot_at)
        assert step(lifecycle, "finalize_release", cleaned, now=pending.slot_at).status == "CLOSED"
        assert lifecycle.redirect_destination(token) is None
        assert lifecycle.lookup_attribution(token)["project_id"] == ctx.project_id
    assert not assignments.list_project(ctx.project_id)
    # New project gets a fresh reviewed allocation and profile generation, not
    # the historical A assignment or a stale job. No state is copied from A.
    new_community = replace(COMMUNITY, peer_id=COMMUNITY.peer_id + 1)
    bctx, bversion, _, _ = _reviewed_scope(
        store,
        accounts[:1],
        _settings(),
        candidates=tuple(replace(c, community=new_community) for c in CANDIDATES),
        now=pending.slot_at,
        slot_minutes=(15, 16),
    )
    next_binding = _bind(assignments, bctx, bversion, accounts[0], now=pending.slot_at)
    old = bindings[accounts[0]["id"]]
    new_active = activate(
        lifecycle,
        next_binding,
        proposal=draft(next_binding, destination="https://product-b.invalid/start"),
        now=pending.slot_at,
    )
    assert new_active.generation != old.generation
    assert lifecycle.closed_history(bctx.project_id, old.id, generation=old.generation) is None
    assert service.report(bctx.project_id)["confirmed_placements"] == 0
    assert lifecycle.lookup_attribution(tokens[old.id])["project_id"] == ctx.project_id
    assert lifecycle.redirect_destination(tokens[old.id]) is None
    assert (
        lifecycle.redirect_destination(journal(store, new_active)["token"])
        == "https://product-b.invalid/start"
    )
    assert (
        service.dispatch(
            first_action.project_id,
            first_action.action_id,
            content=first_action.content,
            adapter=adapter,
            now=pending.slot_at,
        )
        == result
    )
    assert adapter.calls == 1
    lifecycle.delete_project(
        bctx.project_id,
        expected_scope_revision=lifecycle.scope(bctx.project_id)["revision"],
        now=pending.slot_at,
    )
    releasing = assignments.list_project(bctx.project_id)[0]
    cleaned = step(lifecycle, "cleanup", releasing, now=pending.slot_at)
    assert step(lifecycle, "finalize_release", cleaned, now=pending.slot_at).status == "CLOSED"
    assert service.report(ctx.project_id) == report
    # No real provider call occurred after the fake login and recheck.
    assert pool.provider.calls == Counter(start=3, code=3, check=1)
    assert pool.store.get_session(search["session_id"]) == prior_search
    assert service.report(str(uuid4()))["confirmed_placements"] == 0
    assert_secretless(pool, first, search, second)


def test_new_surfaces_are_off_by_default():
    settings = Settings(_env_file=None)
    assert not settings.account_pool_enabled
    assert not settings.account_pool_live_login_enabled
    assert not settings.community_catalog_preview_enabled
    assert not settings.profile_allocation_preview_enabled
