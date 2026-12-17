from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.community_catalog import FactAttributes
from app.customer_growth_plan_routes import GrowthPlanInput, _input_fields
from app.product_revisions import product_revision
from app.project_growth_plan_store import GrowthPlanVersionStore, fingerprint
from app.project_growth_snapshot import ProjectGrowthSnapshotService
from app.project_profile_strategy import (
    STRATEGY_HEADS,
    STRATEGY_REVIEW_REQUESTS,
    STRATEGY_VERSIONS,
    StrategyConflict,
    StrategyError,
    StrategyRequirement,
    StrategySpec,
    StrategyVersionStore,
    resolve_strategy_context,
    resolve_strategy_plan,
)
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


def _save_plan(store, project_id, *, revision=0, budget="120", key=None):
    project = store.get("customer_acquisition_projects", project_id)
    product_id = project["product_id"]
    snapshot = ProjectGrowthSnapshotService(store).capture(project, days=30, now=NOW)
    request = GrowthPlanInput(days=30, budget_usd=budget, target_customers=12)
    inputs = _input_fields(snapshot, request)
    digest = fingerprint(inputs)
    return GrowthPlanVersionStore(store).save(
        project_id, product_id, expected_revision=revision, idempotency_key=key or uuid4().hex,
        request_hash=fingerprint({"inputs": inputs, "revision": revision}),
        payload={**inputs, "input_digest": digest, "goal_event": snapshot.goal_event,
                 "snapshot_hash": fingerprint({"digest": digest}), "quote": {"selected": None}},
        now=NOW,
    )


def _project(store, *, create_plan=True):
    project_id, product_id, segment_id = [str(uuid4()) for _ in range(3)]
    project = {
        "id": project_id, "product_id": product_id,
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "PARTIZAN"}, "budget_usd": 120,
    }
    product = {
        "id": product_id, "status": "CONFIRMED", "name": "Synthetic bookkeeping tool",
        "description": "Synthetic description", "allowed_channels": ["TELEGRAM"],
    }
    store.put("customer_acquisition_projects", project_id, project)
    store.put("product_intake", product_id, {"product": product})
    store.put("icp_generation", product_id, {
        "product_id": product_id, "product_revision_id": product_revision(product),
        "icps": [{"id": segment_id, "product_id": product_id, "title": "Small business",
                  "pain": "Accounting takes time"}],
    })
    store.put("customer_results_connection", product_id, {
        "project_id": project_id, "revision": uuid4().hex, "asset_type": "website",
        "event_type": "SIGNUP", "selected_at": (NOW - timedelta(days=1)).isoformat(),
    })
    if create_plan:
        _save_plan(store, project_id)
    return project_id, product_id, segment_id


def _spec(**changes):
    fields = dict(
        language="en", market="US", formats=("COMMENT", "DISCUSSION"), method="reviewed_v1",
        filters=FactAttributes(languages=("en",), markets=("US",), topics=("business",)),
        need="Synthetic time saving", positioning="Bookkeeping support",
        offer="Offer product walkthrough", interest_mechanism="Demonstrated use case",
        event_path="Walkthrough then verified registration",
        success_criterion="Verified unique signups", stop_condition="Stop if cap reached or access denied",
        sample_size=3, max_placements=5, max_test_spend_usd=Decimal("10"),
        valid_until=NOW + timedelta(days=3), approval_ref="review_fixture",
    )
    return StrategySpec(**{**fields, **changes})


def _save(service, ctx, spec=None, *, expected=0, key=None, strategy_id=None, now=NOW):
    return service.save_reviewed(
        ctx, spec or _spec(), expected_revision=expected, idempotency_key=key or uuid4().hex,
        strategy_id=strategy_id, now=now,
    )


@pytest.fixture
def data():
    store = MemoryRuntimeStateStore()
    project_id, product_id, segment_id = _project(store)
    context, snapshot, request = resolve_strategy_plan(
        store, project_id, segment_id, expected_plan_revision=1, now=NOW,
    )
    assert request["budget_usd"] == "120" and snapshot.product_revision == context.product_revision
    return store, project_id, product_id, segment_id, context


def test_unknown_strategy_preview_read_only_and_review_is_one_idempotent_request(data):
    store, *_, ctx = data
    service = StrategyVersionStore(store)
    before = deepcopy(store._payloads)
    comment = StrategyRequirement("en", "US", ("COMMENT",))
    discussion = StrategyRequirement("en", "US", ("DISCUSSION",))
    preview = service.select(ctx, comment, now=NOW)
    assert preview.status == "NEEDS_REVIEW" and preview.version is None
    assert not preview.execution_authorized and store._payloads == before
    first = service.request_review(ctx, comment, now=NOW)
    assert first == service.request_review(ctx, comment, now=NOW)
    combined = service.request_review(ctx, discussion, now=NOW)
    assert first["review_key"] == combined["review_key"] == preview.review_key
    assert combined["formats"] == ["COMMENT", "DISCUSSION"]
    assert not combined["paid_call_enabled"] and not combined["execution_authorized"]
    assert len(store.list_namespace(STRATEGY_REVIEW_REQUESTS)) == 1
    assert not store.list_namespace(STRATEGY_VERSIONS)


def test_one_reviewed_hypothesis_multiple_formats_and_immutable_versions(data):
    store, *_, ctx = data
    service = StrategyVersionStore(store)
    request = StrategyRequirement("en", "US", ("COMMENT", "DISCUSSION"))
    service.request_review(ctx, request, now=NOW)
    version = _save(service, ctx, key="same")
    assert _save(service, ctx, key="same") == version
    assert service.select(ctx, request, now=NOW).version == version
    for mode in request.formats:
        assert service.select(ctx, StrategyRequirement("en", "US", (mode,)), now=NOW).version == version
    assert service.request_review(ctx, request, now=NOW) is None
    assert store.list_namespace(STRATEGY_REVIEW_REQUESTS)[0]["status"] == "REVIEWED"
    with pytest.raises(StrategyConflict, match="STRATEGY_REVISION_CHANGED"):
        _save(service, ctx)
    with pytest.raises(StrategyConflict, match="STRATEGY_IDEMPOTENCY_CONFLICT"):
        _save(service, ctx, _spec(offer="Alternative"), key="same")
    updated = _save(service, ctx, _spec(offer="Alternative"), expected=1, strategy_id=version.strategy_id)
    assert updated.revision == 2 and updated.strategy_id == version.strategy_id
    assert service.select(ctx, request, now=NOW).version == updated
    assert store.get(STRATEGY_VERSIONS, f"{version.strategy_id}:1")["spec"]["offer"] == version.spec.offer
    assert len(store.list_namespace(STRATEGY_HEADS)) == 1


def test_reuse_across_compatible_current_plan_but_budget_reduction_requires_review(data):
    store, project_id, _, segment_id, ctx = data
    service = StrategyVersionStore(store)
    request = StrategyRequirement("en", "US", ("COMMENT",))
    original = _save(service, ctx)
    _save_plan(store, project_id, revision=1, budget="110")
    with pytest.raises(StrategyConflict, match="GROWTH_PLAN_CHANGED"):
        service.select(ctx, request, now=NOW)
    second_context = resolve_strategy_context(store, project_id, segment_id, now=NOW)
    assert second_context.plan_revision == 2
    assert service.select(second_context, request, now=NOW).version == original
    _save_plan(store, project_id, revision=2, budget="5")
    third_context = resolve_strategy_context(store, project_id, segment_id, now=NOW)
    assert service.select(third_context, request, now=NOW).status == "NEEDS_REVIEW"
    with pytest.raises(StrategyError, match="STRATEGY_TEST_LIMIT_UNSUPPORTED"):
        _save(service, third_context, expected=1, strategy_id=original.strategy_id)


def test_new_goal_or_segment_revision_does_not_reuse_and_old_context_rejected(data):
    store, project_id, product_id, segment_id, ctx = data
    service = StrategyVersionStore(store)
    request = StrategyRequirement("en", "US", ("COMMENT",))
    _save(service, ctx)
    audience = deepcopy(store.get("icp_generation", product_id))
    audience["icps"][0]["pain"] = "New independently reviewed need"
    store.put("icp_generation", product_id, audience)
    with pytest.raises(StrategyConflict, match="STRATEGY_CONTEXT_CHANGED"):
        service.select(ctx, request, now=NOW)
    second = resolve_strategy_context(store, project_id, segment_id, now=NOW)
    assert second.segment_revision != ctx.segment_revision
    assert service.select(second, request, now=NOW).status == "NEEDS_REVIEW"
    _save(service, second)
    goal = store.get("customer_results_connection", product_id)
    store.put("customer_results_connection", product_id, {**goal, "revision": uuid4().hex})
    with pytest.raises(StrategyConflict, match="GROWTH_PLAN_STALE"):
        resolve_strategy_context(store, project_id, segment_id, now=NOW)
    _save_plan(store, project_id, revision=1)
    third = resolve_strategy_context(store, project_id, segment_id, now=NOW)
    assert service.select(third, request, now=NOW).status == "NEEDS_REVIEW"


def test_isolated_product_and_invalid_segments_no_cross_project_reuse(data):
    store, _, product_id, segment_id, ctx = data
    service = StrategyVersionStore(store)
    request = StrategyRequirement("en", "US", ("COMMENT",))
    _save(service, ctx)
    another_project, _, another_segment = _project(store)
    another = resolve_strategy_context(store, another_project, another_segment, now=NOW)
    assert service.select(another, request, now=NOW).version is None
    with pytest.raises(StrategyError, match="SEGMENT_NOT_CURRENT"):
        resolve_strategy_context(store, another_project, segment_id, now=NOW)
    other_project_record = store.get("customer_acquisition_projects", another_project)
    store.put("customer_acquisition_projects", another_project, {
        **other_project_record, "product_id": product_id,
    })
    with pytest.raises(StrategyError, match="PRODUCT_SCOPE_AMBIGUOUS"):
        service.select(ctx, request, now=NOW)


def test_plan_required_and_confirmed_product_and_audience_version(data):
    store, project_id, product_id, segment_id, _ = data
    no_plan_project, _, no_plan_segment = _project(store, create_plan=False)
    with pytest.raises(StrategyError, match="GROWTH_PLAN_REQUIRED"):
        resolve_strategy_context(store, no_plan_project, no_plan_segment, now=NOW)
    product = store.get("product_intake", product_id)["product"]
    store.put("product_intake", product_id, {
        "product": {**product, "description": "New product description"},
    })
    with pytest.raises(StrategyConflict, match="AUDIENCE_REVISION_STALE"):
        resolve_strategy_context(store, project_id, segment_id, now=NOW)


def test_expiry_language_market_formats_and_invalid_spec_are_not_guessed(data):
    store, *_, ctx = data
    service = StrategyVersionStore(store)
    version = _save(service, ctx, _spec(valid_until=NOW + timedelta(minutes=1)))
    for requirement in (
        StrategyRequirement("en", "US", ("STANDALONE",)),
        StrategyRequirement("ru", "US", ("COMMENT",)),
        StrategyRequirement("en", "AE", ("COMMENT",)),
    ):
        assert service.select(ctx, requirement, now=NOW).version is None
    request = StrategyRequirement("en", "US", ("COMMENT",))
    assert service.select(ctx, request, now=NOW).version == version
    assert service.select(ctx, request, now=NOW + timedelta(minutes=1)).version is None
    with pytest.raises(StrategyError, match="FILTER_SCOPE_MISMATCH"):
        _spec(filters=FactAttributes(languages=("en", "ru"), markets=("US",)))
    with pytest.raises(StrategyError, match="INVALID_SAMPLE_LIMIT"):
        _spec(sample_size=6)
    with pytest.raises(StrategyError, match="INVALID_TEST_LIMIT"):
        _spec(max_test_spend_usd=float("nan"))
    with pytest.raises(StrategyError, match="INVALID_HYPOTHESIS_TEXT"):
        _spec(event_path="https://example.com/token")


def test_strategy_guard_is_atomic_against_revision_and_plan_changes(data):
    store, project_id, _, segment_id, ctx = data
    service = StrategyVersionStore(store)
    request = StrategyRequirement("en", "US", ("COMMENT",))
    version = _save(service, ctx)
    checked, guards = service.guard_current(ctx, version.strategy_id, version.revision, request, now=NOW)
    assert checked == version
    assert store.replace_snapshots([*guards, ("synthetic_claim", "a", None, {"logical": True})])
    _save(service, ctx, _spec(positioning="Updated position"), expected=1, strategy_id=version.strategy_id)
    assert not store.replace_snapshots([*guards, ("synthetic_claim", "b", None, {"logical": True})])
    assert store.get("synthetic_claim", "b") is None
    with pytest.raises(StrategyConflict, match="STRATEGY_REVISION_CHANGED"):
        service.guard_current(ctx, version.strategy_id, version.revision, request, now=NOW)
    fresh = service.select(ctx, request, now=NOW).version
    _, guards = service.guard_current(ctx, fresh.strategy_id, fresh.revision, request, now=NOW)
    _save_plan(store, project_id, revision=1)
    assert not store.replace_snapshots([*guards, ("synthetic_claim", "c", None, {"logical": True})])
    assert store.get("synthetic_claim", "c") is None
    latest = resolve_strategy_context(store, project_id, segment_id, now=NOW)
    assert service.select(latest, request, now=NOW).version == fresh


def test_forged_context_budget_and_revision_do_not_create_records(data):
    store, *_, ctx = data
    service = StrategyVersionStore(store)
    before = deepcopy(store._payloads)
    with pytest.raises(StrategyConflict, match="STRATEGY_CONTEXT_CHANGED"):
        _save(service, replace(ctx, budget_usd=Decimal("5000")))
    assert store._payloads == before


def test_concurrent_initial_strategy_has_one_winner(data, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store, *_, ctx = data
    wait = Barrier(2)
    original = store.replace_snapshots

    def racing(changes):
        if any(ns == STRATEGY_HEADS for ns, _, _, _ in changes):
            wait.wait(timeout=5)
        return original(changes)

    monkeypatch.setattr(store, "replace_snapshots", racing)

    def save(key):
        try:
            return _save(StrategyVersionStore(store), ctx, key=key)
        except StrategyConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        versions = list(executor.map(save, ["worker_1", "worker_2"]))
    assert len([version for version in versions if version is not None]) == 1
    assert len(store.list_namespace(STRATEGY_HEADS)) == len(store.list_namespace(STRATEGY_VERSIONS)) == 1


def test_goal_change_invalidates_guard_before_claim(data):
    store, _, product_id, _, ctx = data
    service = StrategyVersionStore(store)
    version = _save(service, ctx)
    request = StrategyRequirement("en", "US", ("COMMENT",))
    _, guards = service.guard_current(ctx, version.strategy_id, version.revision, request, now=NOW)
    goal = store.get("customer_results_connection", product_id)
    store.put("customer_results_connection", product_id, {**goal, "revision": uuid4().hex})
    assert not store.replace_snapshots([*guards, ("synthetic_claim", "d", None, {"logical": True})])


def test_plan_period_expiration_cannot_be_reused(data):
    store, project_id, _, segment_id, _ = data
    with pytest.raises(StrategyConflict, match="GROWTH_PLAN_PERIOD_EXPIRED"):
        resolve_strategy_context(store, project_id, segment_id, now=NOW + timedelta(days=30))
