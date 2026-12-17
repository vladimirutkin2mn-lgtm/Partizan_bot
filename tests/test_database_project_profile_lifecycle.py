"""P6 races in isolated UUID-prefixed namespaces of disposable CI PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_database_project_profile_assignments import (
    _safe_ci_database,
    _Scope,
    _ScopedStore,
)
from test_project_profile_assignments import NOW, make_fixture
from test_project_profile_lifecycle import (
    DAY,
    MINUTE,
    activate,
    journal,
    review,
    seed,
    step,
)

from app.project_profile_assignments import BINDINGS, SCOPES, AssignmentError, ProfileAssignments
from app.project_profile_lifecycle import CLOSED, LifecycleError, PausePolicy, ProfileLifecycle

pytestmark = pytest.mark.skipif(not _safe_ci_database(), reason="requires isolated CI PostgreSQL")


@pytest.fixture()
def isolated_scope():
    scope = _Scope()
    try:
        yield scope
    finally:
        scope.cleanup()


def test_postgres_cleanup_readback_releases_exactly_one_generation(isolated_scope):
    store = _ScopedStore(isolated_scope)
    first = make_fixture(store, accounts=1)
    binding = first.assign()
    service = ProfileLifecycle(first.service)
    seed(service, binding)
    active = activate(service, binding)
    token = journal(store, active)["token"]
    releasing = step(service, "begin_release", active)
    cleaned = step(service, "cleanup", releasing)
    second = make_fixture(store, account_ids=first.account_ids, native_ids=first.native_ids)
    with pytest.raises(AssignmentError, match="account_unavailable"):
        second.assign()
    barrier = Barrier(2)

    class RacingStore(_ScopedStore):
        def replace_snapshots(self, changes):
            if any(ns == CLOSED and old is None for ns, _, old, _ in changes):
                barrier.wait(timeout=30)
            return super().replace_snapshots(changes)

    def finalize(_):
        fresh = ProfileLifecycle(ProfileAssignments(RacingStore(isolated_scope), first.applications))
        try:
            return step(fresh, "finalize_release", cleaned)
        except LifecycleError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(finalize, range(2)))
    assert sum(result is not None for result in results) == 1
    assert len(store.list_namespace(CLOSED)) == 1
    assert not store.list_namespace(BINDINGS)
    fresh = ProfileLifecycle(ProfileAssignments(_ScopedStore(isolated_scope), first.applications))
    assert step(fresh, "finalize_release", cleaned).status == "CLOSED"
    next_binding = second.assign()
    next_service = ProfileLifecycle(second.service)
    next_active = activate(next_service, next_binding)
    assert next_active.generation != cleaned.generation
    assert journal(store, next_active)["token"] != token
    assert service.lookup_attribution(token)["project_id"] == first.context.project_id
    assert service.redirect_destination(token) is None
    assert step(fresh, "cleanup", cleaned).status == "CLOSED"
    assert second.service.list_project(second.context.project_id) == (next_active,)


def test_postgres_resume_and_expiry_are_exclusive(isolated_scope):
    store = _ScopedStore(isolated_scope)
    first = make_fixture(store, accounts=1)
    policy = PausePolicy(hold_days=1, warning_days=())
    service = ProfileLifecycle(first.service, policy=policy)
    binding = first.assign()
    seed(service, binding)
    activate(service, binding)
    project = binding.project_id
    paused = service.pause(
        project, reason="TELEGRAM", expected_scope_revision=service.scope(project)["revision"], now=NOW
    )
    approval = review(service, project, NOW + MINUTE)
    barrier = Barrier(2)

    class RacingStore(_ScopedStore):
        def replace_snapshots(self, changes):
            if any(ns == SCOPES for ns, *_ in changes):
                barrier.wait(timeout=30)
            return super().replace_snapshots(changes)

    def attempt(method):
        fresh = ProfileLifecycle(
            ProfileAssignments(RacingStore(isolated_scope), first.applications), policy=policy
        )
        try:
            if method == "resume":
                fresh.resume(
                    project,
                    reason="TELEGRAM",
                    expected_scope_revision=paused["revision"],
                    review=approval,
                    now=NOW + MINUTE,
                )
            else:
                fresh.tick(project, expected_scope_revision=paused["revision"], now=NOW + DAY)
            return method
        except LifecycleError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, ("resume", "expire")))
    assert sum(result is not None for result in results) == 1
    current = first.service.list_project(project)[0]
    assert not current.execution_authorized
    if "expire" in results:
        assert current.status == "RELEASING" and service.scope(project)["disabled"]
    else:
        assert current.status == "ACTIVE" and not service.scope(project)["disabled"]
