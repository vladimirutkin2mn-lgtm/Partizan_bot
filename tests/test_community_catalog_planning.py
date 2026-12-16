"""Synthetic, no-network tests of read-only pre-discovery planning."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.community_catalog import CommunityCatalog, CommunityIdentity, FactAttributes, FitAssessment
from app.community_catalog_planning import CatalogRequest, plan_catalog, simulate_catalog
from app.community_targets import AccountIdentity, CommunityTargets, TargetCandidate
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
END = NOW + timedelta(hours=3)
PROJECT = str(uuid4())
FIRST, SECOND = AccountIdentity(420001), AccountIdentity(420002)
COMMUNITY = CommunityIdentity(1234567, "CHANNEL", "CHANNEL")
POST = TargetCandidate(COMMUNITY, "COMMENT", post_id=71)
ATTRIBUTES = FactAttributes(
    languages=("en", "ru"), markets=("AE",), topics=("technology",), audiences=("developers",),
)
REQUEST = CatalogRequest(
    project_id=PROJECT, product_id=str(uuid4()), product_revision="a" * 64,
    segment_id=str(uuid4()), segment_revision="b" * 64, method="test-v1",
    profiles=(FIRST, SECOND), candidates=(POST,), filters=FactAttributes(languages=("en",)),
)
CONFIRMED = FitAssessment("CONFIRMED", "matching_segment")
REJECTED = FitAssessment("REJECTED", "nonmatching_segment")


def fixture(*, purposes=("STORE", "REUSE", "LLM"), kind="SYNTHETIC", local=False):
    store = MemoryRuntimeStateStore()
    catalog = CommunityCatalog(store)
    catalog.set_permission(
        "source1", source_revision="v1", source_kind=kind,
        scope="PROJECT" if local else "GLOBAL", project_id=PROJECT if local else None,
        purposes=purposes, basis_id="fixture1", expires_at=END, expected_revision=0, now=NOW,
    )
    return store


def facts(store, identity=COMMUNITY, *, expected=0, attributes=ATTRIBUTES):
    return CommunityCatalog(store).put_facts(
        identity, project_id=PROJECT, source_id="source1", source_revision="v1",
        attributes=attributes, method="fixture-v1", verified_at=NOW, expires_at=END,
        expected_revision=expected, now=NOW,
    )


def record_fit(store, row, assessment=CONFIRMED, *, manual=False):
    return CommunityCatalog(store).record_fit(
        REQUEST.context(row), method=REQUEST.method, assessment=assessment, manual=manual,
        ttl=timedelta(hours=1), expected_revision=0, now=NOW,
    )


def grant(store, profile=FIRST, candidate=POST, *, write="ALLOWED"):
    CommunityTargets(store).record_access(
        profile, candidate, read_state="ALLOWED", write_state=write, checked_at=NOW,
        expires_at=END, expected_revision=0,
    )


def never(*_):
    pytest.fail("Unexpected evaluation")


def test_read_only_preview_deduplicates_two_profiles_and_discussion_aliases(monkeypatch):
    store = fixture()
    record_fit(store, facts(store))
    second = replace(POST, post_id=72)
    third = replace(POST, post_id=73)
    discussion = TargetCandidate(CommunityIdentity(34567, "GROUP", "CHANNEL"), "DISCUSSION", post_id=7001)
    CommunityTargets(store).record_comment_alias(discussion, POST, verified=True)
    access = ((FIRST, POST), (FIRST, discussion), (FIRST, second), (SECOND, POST), (SECOND, third))
    for profile, post in access:
        grant(store, profile, post)
    request = replace(REQUEST, candidates=(POST, second, third, discussion, POST))
    snapshot = deepcopy(store._payloads)
    monkeypatch.setattr(CommunityCatalog, "get_or_evaluate", never)
    plan = plan_catalog(store, request, now=NOW)
    counts = plan.summary()
    assert plan.snapshot.execution_authorized is counts["execution_authorized"] is False
    assert counts["permitted_communities"] == counts["matched_communities"] == 1
    assert counts["cached"] == counts["confirmed"] == 1
    assert counts["primary"] == counts["secondary"] == 2
    assert counts["intersection"] == counts["added"] == 1
    assert counts["union"] == 3
    assert counts["paid_searches"] == counts["evaluated"] == 0
    assert counts["exclusions"]["write_unknown"] == 3
    assert store._payloads == snapshot
    secrets = (PROJECT, REQUEST.product_id, str(FIRST.native_account_id), str(COMMUNITY.peer_id), "source1")
    for private in secrets:
        assert private not in json.dumps(counts)
    repeat = simulate_catalog(store, request, now=NOW, evaluator=never, max_evaluations=1)
    assert repeat == plan
    single = plan_catalog(store, replace(request, profiles=(FIRST,)), now=NOW).summary()
    assert single["primary"] == single["union"] == 2
    assert single["added"] == single["secondary"] == single["intersection"] == 0


def test_rejection_for_a_never_blocks_b_and_simulation_never_persists_or_exports_project_data():
    store = fixture()
    record_fit(store, facts(store), REJECTED)
    grant(store, FIRST)
    grant(store, SECOND)
    a = simulate_catalog(store, REQUEST, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert a["rejected"] == a["cached"] == 1
    assert a["union"] == 0
    b = replace(REQUEST, project_id=str(uuid4()))
    fresh = plan_catalog(store, b, now=NOW).summary()
    assert fresh["cached"] == fresh["rejected"] == fresh["union"] == 0
    assert fresh["unknown"] == fresh["unassessed"]["NOT_EVALUATED"] == 1
    observed = []
    before = deepcopy(store._payloads)
    simulated = simulate_catalog(
        store, b, now=NOW, evaluator=lambda row: observed.append(row) or CONFIRMED, max_evaluations=1,
    ).summary()
    assert observed == [ATTRIBUTES]
    assert simulated["union"] == simulated["intersection"] == simulated["evaluated"] == 1
    assert store._payloads == before
    assert plan_catalog(store, b, now=NOW).summary() == fresh


@pytest.mark.parametrize("change", [
    {"product_id": str(uuid4())}, {"product_revision": "c" * 64},
    {"segment_id": str(uuid4())}, {"segment_revision": "d" * 64}, {"method": "test-v2"},
])
def test_fit_reuse_is_bound_to_exact_context_and_method(change):
    store = fixture()
    record_fit(store, facts(store))
    grant(store)
    counts = plan_catalog(store, replace(REQUEST, **change), now=NOW).summary()
    assert counts["unknown"] == 1
    assert counts["cached"] == counts["union"] == 0


def test_expired_or_superseded_fit_and_revoked_grant_are_not_reused():
    store = fixture()
    record_fit(store, facts(store))
    grant(store)
    assert plan_catalog(store, REQUEST, now=NOW + timedelta(hours=1)).summary()["unknown"] == 1
    facts(store, expected=1)
    assert plan_catalog(store, REQUEST, now=NOW).summary()["unknown"] == 1
    CommunityCatalog(store).revoke_permission("source1", expected_revision=1, now=NOW)
    counts = simulate_catalog(store, REQUEST, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert counts["permitted_communities"] == counts["matched_communities"] == counts["unknown"] == 0
    assert counts["exclusions"] == {"NO_REUSABLE_FACTS": 2}


@pytest.mark.parametrize("block", ["no_access", "read_only", "ban", "history", "no_target"])
def test_access_restriction_and_project_history_are_checked_before_evaluation(block):
    store = fixture()
    facts(store)
    request = REQUEST
    if block != "no_access":
        for profile in request.profiles:
            grant(store, profile, write="DENIED" if block == "read_only" else "ALLOWED")
    targets = CommunityTargets(store)
    if block == "ban":
        targets.record_restriction(
            scope="ACCOUNT", community=COMMUNITY, account=FIRST, project_id=PROJECT,
            reason_code="HUMAN_REJECTED", source="HUMAN", restriction_id=uuid4(), observed_at=NOW,
        )
    if block == "history":
        targets.record_history(PROJECT, POST, status="PROCESSED", receipt_id=uuid4())
    if block == "no_target":
        request = replace(request, candidates=())
    result = simulate_catalog(store, request, now=NOW, evaluator=never, max_evaluations=2).summary()
    assert result["unknown"] == result["unassessed"]["NO_ELIGIBLE_TARGET"] == 1
    assert result["union"] == result["evaluated"] == 0


@pytest.mark.parametrize("filters", [
    FactAttributes(languages=("ar",)), FactAttributes(markets=("DE",)),
    FactAttributes(topics=("sports",)), FactAttributes(audiences=("students",)),
])
def test_filters_require_a_match_in_every_requested_dimension(filters):
    store = fixture()
    facts(store)
    grant(store)
    request = replace(REQUEST, filters=filters)
    result = simulate_catalog(store, request, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert result["permitted_communities"] == 1
    assert result["matched_communities"] == 0
    assert result["exclusions"] == {"FILTER_MISMATCH": 2}


def test_legacy_metadata_and_private_or_unlicensed_facts_cannot_seed_planning():
    store = fixture(local=True)
    facts(store)
    grant(store)
    project_b = replace(REQUEST, project_id=str(uuid4()))
    for namespace in ("telegram_community_registry", "telegram_audience_fit_cache"):
        store.put(namespace, "private", {
            "project_id": project_b.project_id, "telegram_entity_id": COMMUNITY.peer_id,
            "about": "private raw text", "community_fit_pass": True,
        })
    result = simulate_catalog(store, project_b, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert result["permitted_communities"] == result["cached"] == result["union"] == 0
    assert result["exclusions"] == {"NO_REUSABLE_FACTS": 2}


def test_reuse_permission_does_not_authorize_model_processing_but_permits_manual_fit():
    store = fixture(purposes=("STORE", "REUSE"))
    row = facts(store)
    grant(store)
    result = simulate_catalog(store, REQUEST, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert result["unassessed"] == {"LLM_NOT_PERMITTED": 1}
    record_fit(store, row, manual=True)
    result = simulate_catalog(store, REQUEST, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert result["union"] == result["cached"] == 1


def test_simulation_requires_a_synthetic_grant_an_ephemeral_store_and_explicit_bounded_capacity():
    licensed = fixture(kind="INDEPENDENT_LICENSED")
    facts(licensed)
    grant(licensed)
    result = simulate_catalog(licensed, REQUEST, now=NOW, evaluator=never, max_evaluations=1).summary()
    assert result["unassessed"] == {"OFFLINE_SIMULATION_ONLY": 1}
    store = fixture()
    posts = [POST, replace(POST, community=replace(COMMUNITY, peer_id=1234568))]
    for post in posts:
        facts(store, post.community)
        grant(store, FIRST, post)
        grant(store, SECOND, post)
    request = replace(REQUEST, candidates=tuple(posts))
    result = simulate_catalog(store, request, now=NOW, evaluator=lambda _: CONFIRMED, max_evaluations=1)
    assert result.summary()["evaluated"] == result.summary()["union"] == 1
    assert result.summary()["unassessed"] == {"BUDGET_EXHAUSTED": 1}
    with pytest.raises(ValueError, match="INVALID_EVALUATION_BUDGET"):
        simulate_catalog(store, request, now=NOW, evaluator=never, max_evaluations=True)
    store.ephemeral = False
    with pytest.raises(ValueError, match="OFFLINE_SIMULATION_ONLY"):
        simulate_catalog(store, request, now=NOW, evaluator=never, max_evaluations=1)


@pytest.mark.parametrize("change", ["grant", "history", "restriction", "fit", "facts"])
def test_evidence_changed_mid_preview_rejects_entire_result_without_repeating_evaluation(change):
    store = fixture()
    row = facts(store)
    grant(store, FIRST)
    grant(store, SECOND)
    calls = []

    def changed(attributes):
        calls.append(attributes)
        if change == "grant":
            CommunityCatalog(store).revoke_permission("source1", expected_revision=1, now=NOW)
        elif change == "restriction":
            CommunityTargets(store).record_restriction(
                scope="PROJECT", project_id=PROJECT, community=COMMUNITY, observed_at=NOW,
                reason_code="HUMAN_REJECTED", source="HUMAN", restriction_id=uuid4(),
            )
        elif change == "history":
            CommunityTargets(store).record_history(PROJECT, POST, status="CLAIMED", receipt_id=uuid4())
        elif change == "fit":
            record_fit(store, row, REJECTED, manual=True)
        else:
            facts(store, expected=1)
        return CONFIRMED

    with pytest.raises(ValueError, match="CATALOG_SNAPSHOT_CHANGED"):
        simulate_catalog(store, REQUEST, now=NOW, evaluator=changed, max_evaluations=2)
    assert calls == [ATTRIBUTES]


def test_surface_mismatch_for_same_canonical_peer_cannot_admit_a_channel_post():
    store = fixture()
    supergroup = replace(COMMUNITY, kind="GROUP")
    assert supergroup.key == COMMUNITY.key
    record_fit(store, facts(store, supergroup))
    grant(store)
    result = plan_catalog(store, REQUEST, now=NOW).summary()
    assert result["union"] == 0
    assert result["exclusions"] == {"NO_REUSABLE_FACTS": 2}
