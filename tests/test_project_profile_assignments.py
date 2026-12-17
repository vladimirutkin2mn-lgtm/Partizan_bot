"""Synthetic, scope-isolated tests of the logical P5 store (no live credentials)."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from test_project_profile_strategy import NOW, _project, _spec

from app.account_pool_store import (
    ACCOUNT_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
)
from app.account_pool_telegram import TelegramApplication
from app.community_catalog import CommunityCatalog, CommunityIdentity, FactAttributes, FitAssessment
from app.community_catalog_planning import CatalogRequest
from app.community_targets import AccountIdentity, CommunityTargets, TargetCandidate
from app.project_growth_plan_store import fingerprint
from app.project_profile_allocation import (
    ALLOCATION_DECISION_HISTORY,
    ALLOCATION_DECISION_NAMESPACE,
    CAPACITY_NAMESPACE,
)
from app.project_profile_assignments import (
    BINDINGS,
    CLAIMS,
    AssignmentError,
    ProfileAssignments,
)
from app.project_profile_strategy import (
    StrategyContext,
    StrategyRequirement,
    StrategyVersion,
    StrategyVersionStore,
    resolve_strategy_context,
)
from app.runtime_store import MemoryRuntimeStateStore

HOUR = timedelta(hours=1)


@dataclass
class Fixture:
    store: object
    applications: dict
    context: StrategyContext
    version: StrategyVersion
    requirement: StrategyRequirement
    account_ids: tuple[str, ...]
    native_ids: tuple[int, ...]
    candidates: tuple[TargetCandidate, ...]
    slots: tuple

    @property
    def service(self):
        return ProfileAssignments(self.store, self.applications)

    def assign(self, index=0, request_id=None, *, expected_revision=0):
        return self.service.assign(
            self.context, strategy_id=self.version.strategy_id, strategy_revision=self.version.revision,
            requirement=self.requirement, account_id=self.account_ids[index], role="PUBLISH",
            expected_revision=expected_revision, request_id=request_id or str(uuid4()), now=NOW,
        )

    def reserve(self, binding, index=0, action_id=None):
        candidate = self.candidates[index]
        return self.service.reserve_action(
            binding.project_id, binding.id, generation=binding.generation,
            expected_binding_revision=binding.revision, action_id=action_id or str(uuid4()),
            candidate=candidate, slot_at=self.slots[index], now=NOW,
        )

    def close(self, binding, claim, outcome="SIMULATED_CONFIRMED"):
        return self.service.close_action(
            binding.project_id, binding.id, generation=binding.generation,
            action_id=claim.action_id, outcome=outcome, now=NOW,
        )


def make_fixture(store, *, account_ids=None, native_ids=None, accounts=2):
    if account_ids is None:
        account_ids = tuple(str(uuid4()) for _ in range(accounts))
    if native_ids is None:
        native_ids = tuple(uuid4().int % 10**12 + 1 for _ in account_ids)
    application = TelegramApplication(name="fixture", roles=frozenset({"PUBLISH"}),
                                      api_id=1, api_hash="a" * 32)
    applications = {"fixture": application}
    for account_id, native in zip(account_ids, native_ids, strict=True):
        if store.get(ACCOUNT_NAMESPACE, account_id) is not None:
            continue
        sid = str(uuid4())
        store.put(ACCOUNT_NAMESPACE, account_id, {
            "id": account_id, "platform": "TELEGRAM", "ownership": "PARTIZAN", "native_id": native,
            "status": "AUTHORIZED", "username": f"synthetic{native}",
            "session_ids": {"PUBLISH": sid}, "revision": 0,
        })
        store.put(NATIVE_INDEX_NAMESPACE, AccountIdentity(native).key, {"account_id": account_id})
        ref = str(uuid4())
        store.put(VAULT_NAMESPACE, ref, {"kind": "SESSION", "ciphertext": "synthetic-opaque"})
        store.put(SESSION_NAMESPACE, sid, {
            "id": sid, "account_id": account_id, "native_id": native, "role": "PUBLISH",
            "status": "ACTIVE", "last_checked_at": NOW.isoformat(), "revision": 0,
            "application_id": "fixture", "application_revision": application.revision,
            "secret_ref": ref,
        })
    project, _, segment = _project(store)
    context = resolve_strategy_context(store, project, segment, now=NOW, expected_plan_revision=1)
    requirement = StrategyRequirement("en", "US", ("COMMENT", "DISCUSSION"))
    version = StrategyVersionStore(store).save_reviewed(
        context, _spec(), expected_revision=0, idempotency_key=uuid4().hex, now=NOW,
    )
    community = CommunityIdentity(uuid4().int % 10**12 + 1, "CHANNEL", "CHANNEL")
    slots = tuple(NOW + timedelta(minutes=5 * i) for i in range(3))
    candidates = tuple(TargetCandidate(community, "COMMENT", post_id=i + 1) for i in range(3))
    catalog = CommunityCatalog(store)
    source = uuid4().hex
    catalog.set_permission(source, source_revision="v1", source_kind="SYNTHETIC", scope="GLOBAL",
                           purposes=("STORE", "REUSE"), basis_id="fixture", expires_at=NOW + HOUR,
                           expected_revision=0, now=NOW)
    facts = catalog.put_facts(
        community, project_id=project, source_id=source, source_revision="v1",
        attributes=FactAttributes(languages=("en",), markets=("US",), topics=("business",)),
        method="fixture", verified_at=NOW, expires_at=NOW + HOUR, expected_revision=0, now=NOW,
    )
    catalog_request = CatalogRequest(
        project_id=project, product_id=context.product_id, product_revision=context.product_revision,
        segment_id=context.segment_id, segment_revision=context.segment_revision, method=version.spec.method,
        filters=version.spec.filters, profiles=(AccountIdentity(native_ids[0]),), candidates=candidates,
    )
    catalog.record_fit(catalog_request.context(facts), method=version.spec.method,
                       assessment=FitAssessment("CONFIRMED", "manual_review"), manual=True,
                       ttl=HOUR, expected_revision=0, now=NOW)
    target_service = CommunityTargets(store)
    for native in native_ids:
        for candidate in candidates:
            target_service.record_access(
                AccountIdentity(native), candidate, read_state="ALLOWED", write_state="ALLOWED",
                checked_at=NOW, expires_at=NOW + HOUR, expected_revision=0,
            )
    scope = {
        "project_id": project, "product_id": context.product_id,
        "product_revision": context.product_revision, "segment_id": context.segment_id,
        "segment_revision": context.segment_revision, "goal_revision": context.goal_revision,
        "plan_id": context.plan_id, "plan_revision": context.plan_revision,
        "input_digest": context.input_digest,
        "strategy_id": version.strategy_id, "strategy_revision": version.revision,
    }
    evidence = {
        **scope, "approved": True, "revision": 1, "reviewed_by": str(uuid4()), "observed_at": NOW.isoformat(),
        "valid_until": (NOW + HOUR).isoformat(), "community_limits": {community.key: 3},
        "accounts": [
            {"account_id": aid, "native_id": native, "account_revision": 0, "session_revision": 0,
             "languages": ["en"], "markets": ["US"], "slots": [slot.isoformat() for slot in slots]}
            for aid, native in zip(account_ids, native_ids, strict=True)
        ],
    }
    store.put(CAPACITY_NAMESPACE, project, evidence)
    # Synthetic trusted reviewed allocation record. The integration module's
    # tests exercise the real writer that computes this contract from evidence.
    scheduled = []
    for index, (candidate, slot) in enumerate(zip(candidates, slots, strict=True)):
        author = 0 if index < 2 else min(1, len(account_ids) - 1)
        target = target_service.resolve(project, candidate)
        scheduled.append({
            "account_id": account_ids[author], "native_id": native_ids[author], "at": slot.isoformat(),
            "target_key": target.key, "community_key": target.community.key, "candidate_key": candidate.key,
            "actual_community_key": candidate.community.key,
        })
    decision = {
        **scope, "approved": True, "revision": 1, "reviewed_by": str(uuid4()),
        "snapshot_hash": "a" * 64, "capacity_revision": 1, "capacity_digest": fingerprint(evidence),
        "verified_until": (NOW + HOUR).isoformat(), "reviewed_at": NOW.isoformat(),
        "selected_spend_usd": "4",
        "selected_profiles": len(account_ids), "selected_actions": 3, "daily_limit": 3,
        "eligible_account_ids": list(account_ids), "slots": scheduled,
        "execution_authorized": False, "created_at": NOW.isoformat(),
    }
    store.put(ALLOCATION_DECISION_NAMESPACE, project, decision)
    store.put(ALLOCATION_DECISION_HISTORY, f"{project}:1", decision)
    return Fixture(store, applications, context, version, requirement, tuple(account_ids),
                   tuple(native_ids), candidates, slots)


def test_two_bindings_and_two_sequential_claims_preserve_same_generation():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    first, second = fixture.assign(0), fixture.assign(1)
    assert first.generation != second.generation
    assert first.status == second.status == "RESERVED"
    one = fixture.reserve(first, 0)
    assert not one.execution_authorized
    closed = fixture.close(first, one)
    assert closed.status == "SIMULATED_CONFIRMED"
    two = fixture.reserve(first, 1)
    assert one.generation == two.generation == first.generation and one.action_id != two.action_id
    assert fixture.close(first, two).status == "SIMULATED_CONFIRMED"
    assert fixture.close(second, fixture.reserve(second, 2)).status == "SIMULATED_CONFIRMED"
    assert len(fixture.service.list_claims(first.project_id)) == 3
    assert len(fixture.service.list_project(first.project_id)) == 2


def test_idempotence_and_changed_intent_is_conflict():
    fixture = make_fixture(MemoryRuntimeStateStore())
    request = str(uuid4())
    binding = fixture.assign(request_id=request)
    assert fixture.assign(request_id=request) == binding
    with pytest.raises(AssignmentError, match="idempotency_conflict"):
        fixture.assign(1, request_id=request)
    aid = str(uuid4())
    claim = fixture.reserve(binding, action_id=aid)
    assert fixture.reserve(binding, action_id=aid) == claim
    with pytest.raises(AssignmentError, match="idempotency_conflict"):
        fixture.reserve(binding, index=1, action_id=aid)
    assert fixture.close(binding, claim) == fixture.close(binding, claim)
    with pytest.raises(AssignmentError, match="claim_closed"):
        fixture.close(binding, claim, "UNKNOWN")


def test_unknown_locks_project_target_and_quarantines_account():
    fixture = make_fixture(MemoryRuntimeStateStore())
    binding = fixture.assign()
    other = fixture.assign(1)
    claim = fixture.reserve(binding)
    assert fixture.close(binding, claim, "UNKNOWN").status == "UNKNOWN"
    assert fixture.service.list_project(binding.project_id)[0].status in {"RESERVED", "QUARANTINED"}
    by_id = {row.id: row for row in fixture.service.list_project(binding.project_id)}
    assert by_id[binding.id].status == "QUARANTINED"
    with pytest.raises(AssignmentError, match="binding_unavailable"):
        fixture.reserve(binding, index=1)
    with pytest.raises(AssignmentError, match="slot_not_selected|target_claimed"):
        fixture.reserve(other)
    with pytest.raises(AssignmentError, match="claim_closed"):
        fixture.close(binding, claim, "PROVEN_NO_EFFECT")


def test_proven_no_effect_releases_only_logical_claim_not_binding():
    fixture = make_fixture(MemoryRuntimeStateStore())
    binding = fixture.assign()
    claim = fixture.reserve(binding)
    assert fixture.close(binding, claim, "PROVEN_NO_EFFECT").status == "PROVEN_NO_EFFECT"
    next_claim = fixture.reserve(binding)
    assert next_claim.action_id != claim.action_id and next_claim.generation == claim.generation


def test_concurrent_native_binding_conflict_across_projects_and_no_identity_leak():
    barrier = Barrier(2)

    class RacingStore(MemoryRuntimeStateStore):
        def replace_snapshots(self, changes):
            if any(ns == BINDINGS and old is None for ns, _, old, _ in changes):
                barrier.wait(timeout=5)
            return super().replace_snapshots(changes)

    store = RacingStore()
    a = make_fixture(store, accounts=1)
    b = make_fixture(store, account_ids=a.account_ids, native_ids=a.native_ids)

    def try_assign(fixture):
        try:
            return fixture.assign()
        except AssignmentError as exc:
            assert str(exc) == "assignment_conflict"
            return None

    with ThreadPoolExecutor(2) as workers:
        results = tuple(workers.map(try_assign, (a, b)))
    assert sum(result is not None for result in results) == 1
    winner, loser = (a, b) if results[0] else (b, a)
    assert len(winner.service.list_project(winner.context.project_id)) == 1
    assert loser.service.list_project(loser.context.project_id) == ()
    assert loser.service.available_accounts(loser.context.project_id, "PUBLISH", now=NOW) == ()


def test_readiness_revocation_legacy_and_stale_revision_block_assignment():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    aid = fixture.account_ids[0]
    account = store.get(ACCOUNT_NAMESPACE, aid)
    sid = account["session_ids"]["PUBLISH"]
    row = store.get(SESSION_NAMESPACE, sid)
    store.put(SESSION_NAMESPACE, sid, {**row, "status": "REVOKED"})
    with pytest.raises(AssignmentError, match="account_unavailable"):
        fixture.assign()
    store.put(SESSION_NAMESPACE, sid, row)
    store.put("customer_telegram_connection", str(uuid4()), {"telegram_user_id": fixture.native_ids[0]})
    with pytest.raises(AssignmentError, match="account_unavailable"):
        fixture.assign()
    assert fixture.service.list_project(fixture.context.project_id) == ()


def test_current_revoked_target_permission_and_account_ban_no_claim():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    binding = fixture.assign()
    other = fixture.assign(1)
    CommunityTargets(store).record_restriction(
        restriction_id=str(uuid4()), scope="ACCOUNT", account=binding.identity,
        project_id=fixture.context.project_id, community=fixture.candidates[2].community,
        candidate=fixture.candidates[2], reason_code="ACCOUNT_BANNED_IN_COMMUNITY",
        source="PROVIDER", observed_at=NOW,
    )
    before = deepcopy(store._payloads)
    with pytest.raises(AssignmentError, match="target_unavailable"):
        fixture.reserve(other, 2)
    assert store._payloads == before
    assert store.list_namespace(CLAIMS) == []


def test_deficit_requires_reviewed_evidence_and_coalesces_same_role():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store, accounts=1)
    project = fixture.context.project_id
    kwargs = dict(strategy_id=fixture.version.strategy_id, strategy_revision=fixture.version.revision,
                  requirement=fixture.requirement, role="PUBLISH", now=NOW)
    with pytest.raises(AssignmentError, match="compatible_profile_available"):
        fixture.service.request_deficit(fixture.context, **kwargs)
    evidence = store.get(CAPACITY_NAMESPACE, project)
    store.delete(CAPACITY_NAMESPACE, project)
    with pytest.raises(AssignmentError, match="profile_capacity_unverified"):
        fixture.service.request_deficit(fixture.context, **kwargs)
    store.put(CAPACITY_NAMESPACE, project, {**evidence, "accounts": []})
    request = fixture.service.request_deficit(fixture.context, **kwargs)
    assert request == fixture.service.request_deficit(fixture.context, **kwargs)
    assert fixture.service.list_deficits(project) == (request,)
    assert fixture.service.list_project(project) == ()


def test_forged_allocation_and_stale_generation_do_not_reserve():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    project = fixture.context.project_id
    decision = store.get(ALLOCATION_DECISION_NAMESPACE, project)
    store.put(ALLOCATION_DECISION_NAMESPACE, project, {**decision, "approved": False})
    with pytest.raises(AssignmentError, match="allocation_review_required"):
        fixture.assign()
    store.put(ALLOCATION_DECISION_NAMESPACE, project, decision)
    binding = fixture.assign()
    with pytest.raises(AssignmentError, match="binding_unavailable"):
        fixture.service.reserve_action(
            project, binding.id, generation=str(uuid4()), expected_binding_revision=binding.revision,
            action_id=str(uuid4()), candidate=fixture.candidates[0], slot_at=fixture.slots[0], now=NOW,
        )
    assert fixture.service.list_claims(project) == ()


def test_review_revision_requires_rebinding_before_claim_and_preserves_native_generation():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    binding = fixture.assign()
    decision = store.get(ALLOCATION_DECISION_NAMESPACE, binding.project_id)
    changed = {**decision, "revision": 2}
    store.put(ALLOCATION_DECISION_NAMESPACE, binding.project_id, changed)
    store.put(ALLOCATION_DECISION_HISTORY, f"{binding.project_id}:2", changed)
    with pytest.raises(AssignmentError, match="allocation_revision_conflict"):
        fixture.reserve(binding)
    updated = fixture.assign(expected_revision=binding.revision)
    assert updated.id == binding.id and updated.generation == binding.generation
    assert updated.revision == binding.revision + 1
    assert updated.allocation_revision == 2
    assert fixture.reserve(updated).allocation_revision == 2


def test_needs_setup_readiness_is_not_a_logical_claim_permission():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    account = store.get(ACCOUNT_NAMESPACE, fixture.account_ids[0])
    store.put(ACCOUNT_NAMESPACE, account["id"], {**account, "status": "NEEDS_SETUP", "username": None})
    binding = fixture.assign()
    assert binding.status == "RESERVED"
    with pytest.raises(AssignmentError, match="account_unavailable"):
        fixture.reserve(binding)


def test_concurrent_logical_claims_for_same_selected_target_one_wins():
    barrier = Barrier(2)

    class RacingStore(MemoryRuntimeStateStore):
        def replace_snapshots(self, changes):
            if any(ns == CLAIMS and old is None for ns, _, old, _ in changes):
                barrier.wait(timeout=5)
            return super().replace_snapshots(changes)

    fixture = make_fixture(RacingStore())
    binding = fixture.assign()

    def reserve(_):
        try:
            return fixture.reserve(binding)
        except AssignmentError as exc:
            assert str(exc) == "claim_conflict"
            return None

    with ThreadPoolExecutor(2) as workers:
        claims = tuple(workers.map(reserve, range(2)))
    assert sum(claim is not None for claim in claims) == 1
    assert len(fixture.service.list_claims(binding.project_id)) == 1


def test_orphan_vault_ref_does_not_pretend_account_ready():
    store = MemoryRuntimeStateStore()
    fixture = make_fixture(store)
    account = store.get(ACCOUNT_NAMESPACE, fixture.account_ids[0])
    session = store.get(SESSION_NAMESPACE, account["session_ids"]["PUBLISH"])
    store.delete(VAULT_NAMESPACE, session["secret_ref"])
    assert fixture.service.ready_account(account["id"], "PUBLISH", now=NOW) is None
    with pytest.raises(AssignmentError, match="account_unavailable"):
        fixture.assign()
