"""P6 synthetic acceptance. All provider snapshots and URLs are fixtures."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from test_project_profile_assignments import NOW, make_fixture

from app.account_pool_store import ACCOUNT_NAMESPACE, SESSION_NAMESPACE
from app.project_profile_assignments import BINDINGS, CLAIMS, DEFICITS, SCOPES, AssignmentError
from app.project_profile_lifecycle import (
    ATTRIBUTION,
    CLOSED,
    NOTICES,
    QUARANTINE,
    VERSIONS,
    LifecycleError,
    PausePolicy,
    ProfileDraft,
    ProfileLifecycle,
    ResumeReview,
)
from app.project_profile_synthetic import (
    SYNTHETIC_PROFILES,
    SyntheticProfile,
    SyntheticProfileError,
)
from app.runtime_store import MemoryRuntimeStateStore

MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)


def step(lifecycle, method, binding, *, now=NOW, **kwargs):
    return getattr(lifecycle, method)(
        binding.project_id,
        binding.id,
        generation=binding.generation,
        revision=binding.revision,
        now=now,
        **kwargs,
    )


def stored(lifecycle, binding):
    return lifecycle.assignments.list_project(binding.project_id)[0]


def journal(store, binding):
    return store.get(VERSIONS, f"{binding.id}:{binding.generation}")


def seed(lifecycle, binding):
    neutral = SyntheticProfile(
        "Neutral fixture", username="neutral_fixture", avatar_sha256="a" * 64, gallery=("a" * 64,)
    )
    lifecycle.provider.seed_neutral(binding.identity, neutral)
    return neutral


def draft(binding, *, destination="https://product-a.invalid/start", **kwargs):
    values = dict(
        project_id=binding.project_id,
        product_id=binding.product_id,
        plan_revision=binding.plan_revision,
        strategy_id=binding.strategy_id,
        strategy_revision=binding.strategy_revision,
        reviewer_id=str(uuid4()),
        destination=destination,
        display_name="Fixture A",
        bio="Try it",
        username="fixture_a",
        avatar_sha256="b" * 64,
        stories=("story-fixture",),
        approved_fields=("display_name", "bio", "username", "avatar_sha256", "gallery", "stories", "links"),
    )
    return ProfileDraft(**{**values, **kwargs})


def activate(lifecycle, binding, *, proposal=None, now=NOW):
    prepared = step(lifecycle, "prepare", binding, draft=proposal or draft(binding), now=now)
    assert prepared.status == "PREPARING"
    applied = step(lifecycle, "apply", prepared, now=now)
    assert applied.status == "PREPARING"
    active = step(lifecycle, "confirm", applied, now=now)
    assert active.status == "ACTIVE" and not active.execution_authorized
    return active


def close(lifecycle, binding, *, now=NOW):
    releasing = step(lifecycle, "begin_release", binding, now=now)
    cleaned = step(lifecycle, "cleanup", releasing, now=now)
    assert cleaned.status == "RELEASING"
    return step(lifecycle, "finalize_release", cleaned, now=now)


def revision(lifecycle, project):
    return lifecycle.scope(project)["revision"]


def review(lifecycle, project, now=NOW, **kwargs):
    return ResumeReview(
        **{
            **dict(
                project_id=project,
                scope_revision=revision(lifecycle, project),
                reviewer_id=str(uuid4()),
                checked_at=now,
                valid_until=now + MINUTE,
                rights_verified=True,
                funds_verified=True,
            ),
            **kwargs,
        }
    )


@pytest.fixture()
def fixture():
    f = make_fixture(MemoryRuntimeStateStore(), accounts=1)
    lifecycle = ProfileLifecycle(f.service)
    binding = f.assign()
    neutral = seed(lifecycle, binding)
    return f, lifecycle, binding, neutral


def second_project(fixture):
    return make_fixture(fixture.store, account_ids=fixture.account_ids, native_ids=fixture.native_ids)


def manual(lifecycle, binding, **changes):
    provider = lifecycle.provider.read(binding.identity.key)
    profile = replace(SyntheticProfile.parse(provider["current"]), **changes)
    lifecycle.provider.simulate_manual_change(binding.identity.key, provider["revision"], profile)
    return profile


def test_two_projects_complete_lifecycle_and_old_generation_never_retargets():
    store = MemoryRuntimeStateStore()
    a = make_fixture(store, accounts=1)
    request_id = str(uuid4())
    initial = a.assign(request_id=request_id)
    service = ProfileLifecycle(a.service)
    neutral = seed(service, initial)
    b = second_project(a)
    assert b.context.project_id != a.context.project_id
    with pytest.raises(AssignmentError, match="account_unavailable"):
        b.assign()
    prepared = step(service, "prepare", initial, draft=draft(initial))
    token = journal(store, prepared)["token"]
    assert service.lookup_attribution(token) is None
    assert service.redirect_destination(token) is None
    assert service.provider.read(initial.identity.key)["current"] == neutral.payload()
    applied = step(service, "apply", prepared)
    assert step(service, "apply", applied) == applied
    assert service.redirect_destination(token) is None
    service = ProfileLifecycle(a.service)  # restart before independent readback
    active = step(service, "confirm", applied)
    assert active.status == "ACTIVE"
    old_attribution = service.lookup_attribution(token)
    assert old_attribution["project_id"] == a.context.project_id
    assert service.redirect_destination(token) == "https://product-a.invalid/start"
    for collection in ("materials", "comments", "memberships", "permissions", "pins"):
        active = step(service, "record_owned_artifact", active, collection=collection)
    manifest = journal(store, active)
    assert len(manifest["owned"]) == 5
    assert manifest["approved_profile"]["materials"] == []
    assert manifest["expected"]["materials"] != []
    assert manifest["expected"]["stories"] == ["story-fixture"]
    claim = a.reserve(active)
    assert claim.generation == active.generation and not claim.execution_authorized
    releasing = step(service, "begin_release", active)
    assert releasing.status == "RELEASING"
    assert service.redirect_destination(token) is None
    assert service.lookup_attribution(token) == old_attribution
    assert a.service.list_claims(active.project_id)[0].status == "PROVEN_NO_EFFECT"
    with pytest.raises(AssignmentError):
        a.close(active, claim)
    with pytest.raises(AssignmentError, match="account_unavailable"):
        b.assign()
    cleaned = step(service, "cleanup", releasing)
    assert step(service, "cleanup", cleaned) == cleaned
    assert service.provider.read(initial.identity.key)["current"] == neutral.payload()
    assert store.get(BINDINGS, initial.identity.key)["status"] == "RELEASING"
    with pytest.raises(AssignmentError, match="account_unavailable"):
        b.assign()
    retired = step(ProfileLifecycle(a.service), "finalize_release", cleaned)
    assert retired.status == "CLOSED" and store.get(BINDINGS, initial.identity.key) is None
    assert len(store.list_namespace(CLOSED)) == 1
    next_binding = b.assign()
    assert next_binding.id != initial.id and next_binding.generation != initial.generation
    b_service = ProfileLifecycle(b.service)
    next_active = activate(
        b_service,
        next_binding,
        proposal=draft(
            next_binding, display_name="Fixture B", destination="https://product-b.invalid/registration"
        ),
    )
    token_b = journal(store, next_active)["token"]
    assert (
        token_b != token and service.redirect_destination(token_b) == "https://product-b.invalid/registration"
    )
    assert service.lookup_attribution(token) == old_attribution
    assert service.redirect_destination(token) is None
    assert service.closed_history(b.context.project_id, initial.id, generation=initial.generation) is None
    assert (
        service.closed_history(a.context.project_id, initial.id, generation=initial.generation)["binding"][
            "status"
        ]
        == "CLOSED"
    )
    assert a.service.list_project(a.context.project_id) == ()
    assert b.service.list_claims(b.context.project_id) == ()
    with pytest.raises(AssignmentError, match="binding_generation_closed"):
        a.assign(request_id=request_id)
    with pytest.raises(AssignmentError):
        a.reserve(active, index=1)
    with pytest.raises(AssignmentError):
        step(service, "record_owned_artifact", active, collection="comments")
    before = deepcopy(store.get(BINDINGS, initial.identity.key))
    assert step(service, "finalize_release", cleaned) == retired
    assert step(service, "cleanup", cleaned) == retired
    assert store.get(BINDINGS, initial.identity.key) == before
    assert not next_active.execution_authorized


def test_review_scope_fields_and_non_synthetic_url_fail_before_apply(fixture):
    f, lifecycle, binding, neutral = fixture
    before = deepcopy(f.store._payloads)
    for proposal, code in [
        (draft(binding, product_id=str(uuid4())), "profile_review_mismatch"),
        (draft(binding, approved_fields=("display_name", "bio", "links")), "profile_fields_not_approved"),
        (draft(binding, destination="https://example.com/start"), "synthetic_destination_required"),
    ]:
        with pytest.raises((LifecycleError, SyntheticProfileError), match=code):
            step(lifecycle, "prepare", binding, draft=proposal)
        assert f.store._payloads == before
    assert lifecycle.provider.read(binding.identity.key)["current"] == neutral.payload()
    assert not f.store.list_namespace(ATTRIBUTION)


def test_apply_does_not_overwrite_manual_edit_and_recovery_requires_review(fixture):
    f, lifecycle, binding, neutral = fixture
    prepared = step(lifecycle, "prepare", binding, draft=draft(binding))
    manual(lifecycle, binding, bio="Manual neutral edit")
    quarantined = step(lifecycle, "apply", prepared)
    assert quarantined.status == "QUARANTINED"
    assert lifecycle.provider.read(binding.identity.key)["current"]["bio"] == "Manual neutral edit"
    assert (
        f.store.get(QUARANTINE, f"{binding.id}:{binding.generation}")["reason"]
        == "profile_changed_before_apply"
    )
    b = second_project(f)
    with pytest.raises(AssignmentError, match="account_unavailable"):
        b.assign()
    with pytest.raises(LifecycleError, match="quarantine_unresolved"):
        step(lifecycle, "retry_release", quarantined, reviewer_id=uuid4())
    provider = lifecycle.provider.read(binding.identity.key)
    lifecycle.provider.simulate_manual_change(binding.identity.key, provider["revision"], neutral)
    retry = step(lifecycle, "retry_release", quarantined, reviewer_id=uuid4())
    assert retry.status == "RELEASING"
    cleaned = step(lifecycle, "cleanup", retry)
    closed = step(lifecycle, "finalize_release", cleaned)
    assert closed.status == "CLOSED"
    assert b.assign().generation != binding.generation


def test_independent_apply_readback_drift_quarantines(fixture):
    f, lifecycle, binding, _ = fixture
    prepared = step(lifecycle, "prepare", binding, draft=draft(binding))
    applied = step(lifecycle, "apply", prepared)
    manual(lifecycle, binding, dialog_links=("unaccounted-dialog",))
    failed = step(lifecycle, "confirm", applied)
    assert failed.status == "QUARANTINED" and not failed.execution_authorized
    assert f.store.get(ATTRIBUTION, journal(f.store, binding)["token"])["status"] == "VOID"
    with pytest.raises(LifecycleError, match="quarantine_unresolved"):
        step(lifecycle, "retry_release", failed, reviewer_id=uuid4())
    assert lifecycle.provider.read(binding.identity.key)["current"]["dialog_links"] == ["unaccounted-dialog"]


def test_cleanup_refuses_unowned_objects_and_late_readback_changes(fixture):
    f, lifecycle, binding, neutral = fixture
    active = activate(lifecycle, binding)
    manual(lifecycle, active, memberships=("unreviewed-membership",))
    releasing = step(lifecycle, "begin_release", active)
    failed = step(lifecycle, "cleanup", releasing)
    assert failed.status == "QUARANTINED"
    assert lifecycle.provider.read(binding.identity.key)["current"]["memberships"] == [
        "unreviewed-membership"
    ]
    with pytest.raises(LifecycleError, match="quarantine_unresolved"):
        step(lifecycle, "retry_release", failed, reviewer_id=uuid4())
    provider = lifecycle.provider.read(binding.identity.key)
    lifecycle.provider.simulate_manual_change(binding.identity.key, provider["revision"], neutral)
    retry = step(lifecycle, "retry_release", failed, reviewer_id=uuid4())
    cleaned = step(lifecycle, "cleanup", retry)
    manual(lifecycle, binding, bio="Changed after cleanup")
    failed = step(lifecycle, "finalize_release", cleaned)
    assert failed.status == "QUARANTINED"
    assert f.store.get(BINDINGS, binding.identity.key) is not None
    assert not f.store.list_namespace(CLOSED)


def test_session_revocation_before_cleanup_retains_native_lock(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    releasing = step(lifecycle, "begin_release", active)
    sid = f.store.get(ACCOUNT_NAMESPACE, binding.account_id)["session_ids"]["PUBLISH"]
    session = f.store.get(SESSION_NAMESPACE, sid)
    f.store.put(SESSION_NAMESPACE, sid, {**session, "status": "REVOKED", "revision": 1})
    quarantined = step(lifecycle, "cleanup", releasing)
    assert quarantined.status == "QUARANTINED"
    assert f.store.get(SESSION_NAMESPACE, sid)["status"] == "REVOKED"
    assert not f.store.list_namespace(CLOSED)
    with pytest.raises(LifecycleError, match="session_or_account_unverified"):
        step(lifecycle, "retry_release", quarantined, reviewer_id=uuid4())


def test_unknown_claim_is_not_canceled_or_replayed_until_reviewed(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    unknown = f.close(active, f.reserve(active), outcome="UNKNOWN")
    quarantined = stored(lifecycle, binding)
    assert unknown.status == "UNKNOWN" and quarantined.status == "QUARANTINED"
    assert lifecycle.redirect_destination(journal(f.store, binding)["token"]) is None
    with pytest.raises(LifecycleError, match="quarantine_unresolved"):
        step(lifecycle, "retry_release", quarantined, reviewer_id=uuid4())
    resolved = step(
        lifecycle,
        "reconcile_unknown",
        quarantined,
        reviewer_id=uuid4(),
        action_id=unknown.action_id,
        outcome="SIMULATED_CONFIRMED",
    )
    assert f.service.list_claims(binding.project_id)[0].status == "SIMULATED_CONFIRMED"
    retry = step(lifecycle, "retry_release", resolved, reviewer_id=uuid4())
    cleaned = step(lifecycle, "cleanup", retry)
    assert step(lifecycle, "finalize_release", cleaned).status == "CLOSED"


def test_pause_reasons_independent_and_repeated_pause_does_not_extend(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    project = binding.project_id
    before = deepcopy(f.store.get("customer_acquisition_projects", project))
    paused = lifecycle.pause(
        project, reason="TELEGRAM", expected_scope_revision=revision(lifecycle, project), now=NOW
    )
    assert stored(lifecycle, active).status == "PAUSED"
    assert (
        lifecycle.pause(
            project, reason="TELEGRAM", expected_scope_revision=paused["revision"], now=NOW + MINUTE
        )
        == paused
    )
    for reason in ("PROJECT", "FUNDS"):
        lifecycle.pause(
            project, reason=reason, expected_scope_revision=revision(lifecycle, project), now=NOW + MINUTE
        )
    assert lifecycle.scope(project)["pause"]["release_at"] == paused["pause"]["release_at"]
    assert not f.service.available_accounts(project, "PUBLISH", now=NOW + MINUTE)
    with pytest.raises(AssignmentError):
        f.reserve(stored(lifecycle, active))
    for reason in ("FUNDS", "PROJECT"):
        lifecycle.resume(
            project,
            reason=reason,
            expected_scope_revision=revision(lifecycle, project),
            review=review(lifecycle, project, NOW + MINUTE),
            now=NOW + MINUTE,
        )
        assert stored(lifecycle, active).status == "PAUSED"
    with pytest.raises(LifecycleError, match="resume_review_required"):
        lifecycle.resume(
            project,
            reason="TELEGRAM",
            expected_scope_revision=revision(lifecycle, project),
            review=review(lifecycle, project, NOW + MINUTE, funds_verified=False),
            now=NOW + MINUTE,
        )
    lifecycle.resume(
        project,
        reason="TELEGRAM",
        expected_scope_revision=revision(lifecycle, project),
        review=review(lifecycle, project, NOW + MINUTE),
        now=NOW + MINUTE,
    )
    assert stored(lifecycle, active).status == "ACTIVE"
    assert lifecycle.scope(project)["pause"] is None
    assert f.store.get("customer_acquisition_projects", project) == before


def test_paused_during_preparing_blocks_apply_and_new_binding(fixture):
    f, lifecycle, binding, _ = fixture
    prepared = step(lifecycle, "prepare", binding, draft=draft(binding))
    project = binding.project_id
    lifecycle.pause(project, reason="TELEGRAM", expected_scope_revision=revision(lifecycle, project), now=NOW)
    with pytest.raises(LifecycleError, match="binding_revision_changed"):
        step(lifecycle, "apply", prepared)
    with pytest.raises(LifecycleError, match="project_scope_stopped"):
        step(lifecycle, "apply", stored(lifecycle, prepared))
    with pytest.raises(AssignmentError, match="project_scope_stopped"):
        f.assign()
    assert lifecycle.scope(project)["reasons"] == ["TELEGRAM"]
    assert stored(lifecycle, binding).status == "PREPARING"
    paused_binding = stored(lifecycle, binding)
    lifecycle.resume(
        project,
        reason="TELEGRAM",
        expected_scope_revision=revision(lifecycle, project),
        review=review(lifecycle, project),
        now=NOW,
    )
    with pytest.raises(LifecycleError, match="binding_revision_changed"):
        step(lifecycle, "apply", paused_binding)
    assert step(lifecycle, "apply", stored(lifecycle, binding)).status == "PREPARING"


def test_resume_manual_conflict_quarantines_not_reactivates(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    project = binding.project_id
    lifecycle.pause(project, reason="PROJECT", expected_scope_revision=revision(lifecycle, project), now=NOW)
    manual(lifecycle, active, bio="Outside edit")
    with pytest.raises(LifecycleError, match="resume_profile_conflict"):
        lifecycle.resume(
            project,
            reason="PROJECT",
            expected_scope_revision=revision(lifecycle, project),
            review=review(lifecycle, project),
            now=NOW,
        )
    assert stored(lifecycle, binding).status == "QUARANTINED"
    assert lifecycle.scope(project)["reasons"] == ["PROJECT"]


def test_warning_timers_are_persisted_and_expiry_is_release_not_resume(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    project = binding.project_id
    paused = lifecycle.pause(
        project, reason="TELEGRAM", expected_scope_revision=revision(lifecycle, project), now=NOW
    )
    assert lifecycle.tick(project, expected_scope_revision=paused["revision"], now=NOW + 10 * DAY) == ()
    for days in (11, 13):
        restarted = ProfileLifecycle(f.service)
        notices = restarted.tick(
            project, expected_scope_revision=revision(restarted, project), now=NOW + days * DAY
        )
        assert len(notices) == 1 and notices[0]["delivered"] is False
        assert notices[0]["timezone"] == "UTC"
        assert (
            restarted.tick(
                project, expected_scope_revision=revision(restarted, project), now=NOW + days * DAY
            )
            == ()
        )
    assert len(f.store.list_namespace(NOTICES)) == 2
    with pytest.raises(LifecycleError, match="pause_expired"):
        lifecycle.resume(
            project,
            reason="TELEGRAM",
            expected_scope_revision=revision(lifecycle, project),
            review=review(lifecycle, project, NOW + 14 * DAY),
            now=NOW + 14 * DAY,
        )
    lifecycle.tick(project, expected_scope_revision=revision(lifecycle, project), now=NOW + 14 * DAY)
    assert lifecycle.scope(project)["disabled"]
    assert lifecycle.scope(project)["stop_reason"] == "PAUSE_EXPIRED"
    assert stored(lifecycle, active).status == "RELEASING"
    assert lifecycle.redirect_destination(journal(f.store, binding)["token"]) is None


def test_disable_and_delete_close_claims_deficits_and_preserve_other_project(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    claim = f.reserve(active)
    project = binding.project_id
    deficit_key = f"{project}:{binding.product_id}:PUBLISH"
    f.store.put(
        DEFICITS,
        deficit_key,
        {
            "id": str(uuid4()),
            "project_id": project,
            "product_id": binding.product_id,
            "role": "PUBLISH",
            "status": "OPEN",
            "revision": 1,
        },
    )
    b = second_project(f)
    before = deepcopy(f.store.get("customer_acquisition_projects", b.context.project_id))
    lifecycle.disable_channel(project, expected_scope_revision=revision(lifecycle, project), now=NOW)
    assert f.store.get(DEFICITS, deficit_key)["status"] == "CANCELLED"
    assert f.store.get(CLAIMS, f"{project}:{claim.action_id}")["status"] == "PROVEN_NO_EFFECT"
    assert f.store.get("customer_acquisition_projects", b.context.project_id) == before
    lifecycle.delete_project(project, expected_scope_revision=revision(lifecycle, project), now=NOW)
    assert lifecycle.scope(project)["deleted"] is True
    releasing = stored(lifecycle, active)
    cleaned = step(lifecycle, "cleanup", releasing)
    assert step(lifecycle, "finalize_release", cleaned).status == "CLOSED"
    with pytest.raises(LifecycleError, match="channel_not_reopenable"):
        lifecycle.reopen_channel(
            project,
            expected_scope_revision=revision(lifecycle, project),
            review=review(lifecycle, project),
            now=NOW,
        )
    assert b.assign().generation != binding.generation


def test_reopening_requires_new_allocation_and_reserved_release_is_safe(fixture):
    f, lifecycle, binding, _ = fixture
    project = binding.project_id
    lifecycle.disable_channel(project, expected_scope_revision=revision(lifecycle, project), now=NOW)
    releasing = stored(lifecycle, binding)
    cleaned = step(lifecycle, "cleanup", releasing)
    assert step(lifecycle, "finalize_release", cleaned).status == "CLOSED"
    lifecycle.reopen_channel(
        project,
        expected_scope_revision=revision(lifecycle, project),
        review=review(lifecycle, project),
        now=NOW,
    )
    assert lifecycle.scope(project)["min_allocation_revision"] == binding.allocation_revision + 1
    with pytest.raises(AssignmentError, match="new_allocation_required"):
        f.assign()


def test_active_profile_drift_blocks_p5_logical_claim_and_preview(fixture):
    f, lifecycle, binding, _ = fixture
    active = activate(lifecycle, binding)
    manual(lifecycle, active, bio="Unexpected change")
    assert not f.service.available_accounts(active.project_id, "PUBLISH", now=NOW)
    with pytest.raises(AssignmentError, match="profile_readback_required"):
        f.reserve(active)
    assert not f.store.list_namespace(CLAIMS)


def test_resume_vs_expiry_scope_cas_never_reactivates_a_releasing_profile():
    class RacingStore(MemoryRuntimeStateStore):
        race = False
        barrier = Barrier(2)

        def replace_snapshots(self, changes):
            if self.race and any(ns == SCOPES for ns, *_ in changes):
                self.barrier.wait(timeout=10)
            return super().replace_snapshots(changes)

    store = RacingStore()
    f = make_fixture(store, accounts=1)
    lifecycle = ProfileLifecycle(f.service, policy=PausePolicy(hold_days=1, warning_days=()))
    binding = f.assign()
    seed(lifecycle, binding)
    active = activate(lifecycle, binding)
    project = binding.project_id
    paused = lifecycle.pause(
        project, reason="TELEGRAM", expected_scope_revision=revision(lifecycle, project), now=NOW
    )
    store.race = True

    def attempt(method):
        try:
            if method == "resume":
                lifecycle.resume(
                    project,
                    reason="TELEGRAM",
                    expected_scope_revision=paused["revision"],
                    review=review(lifecycle, project, NOW + MINUTE),
                    now=NOW + MINUTE,
                )
            else:
                lifecycle.tick(project, expected_scope_revision=paused["revision"], now=NOW + DAY)
            return method
        except LifecycleError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, ("resume", "expire")))
    assert sum(item is not None for item in outcomes) == 1
    current = stored(lifecycle, active)
    if "expire" in outcomes:
        assert current.status == "RELEASING" and lifecycle.scope(project)["disabled"]
    else:
        assert current.status == "ACTIVE" and not lifecycle.scope(project)["disabled"]
    assert not current.execution_authorized
    assert len(store.list_namespace(SYNTHETIC_PROFILES)) == 1


def test_invalid_emulator_readback_is_quarantined_not_reissued(fixture):
    f, lifecycle, binding, _ = fixture
    prepared = step(lifecycle, "prepare", binding, draft=draft(binding))
    applied = step(lifecycle, "apply", prepared)
    provider = lifecycle.provider.read(binding.identity.key)
    f.store.put(SYNTHETIC_PROFILES, binding.identity.key, {**provider, "current": {}})
    quarantined = step(lifecycle, "confirm", applied)
    assert quarantined.status == "QUARANTINED"
    assert lifecycle.redirect_destination(journal(f.store, applied)["token"]) is None
    with pytest.raises(AssignmentError, match="account_unavailable"):
        second_project(f).assign()


def test_failed_cleanup_transaction_keeps_lock_and_retries(fixture, monkeypatch):
    f, lifecycle, binding, neutral = fixture
    active = activate(lifecycle, binding)
    releasing = step(lifecycle, "begin_release", active)
    before = lifecycle.provider.read(binding.identity.key)
    replace_snapshots = f.store.replace_snapshots

    def fail_cleanup(changes):
        if any(ns == SYNTHETIC_PROFILES and old != new for ns, _, old, new in changes):
            return False
        return replace_snapshots(changes)

    monkeypatch.setattr(f.store, "replace_snapshots", fail_cleanup)
    with pytest.raises(LifecycleError, match="lifecycle_conflict"):
        step(lifecycle, "cleanup", releasing)
    assert stored(lifecycle, binding) == releasing
    assert lifecycle.provider.read(binding.identity.key) == before
    with pytest.raises(AssignmentError, match="account_unavailable"):
        second_project(f).assign()
    monkeypatch.setattr(f.store, "replace_snapshots", replace_snapshots)
    cleaned = step(lifecycle, "cleanup", releasing)
    assert lifecycle.provider.read(binding.identity.key)["current"] == neutral.payload()
    assert step(lifecycle, "finalize_release", cleaned).status == "CLOSED"
