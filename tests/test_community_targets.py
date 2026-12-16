"""Offline P4 access, restriction, history and immutable comparison regressions."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.community_catalog import CommunityIdentity
from app.community_targets import (
    ACCESS_NAMESPACE,
    AccountIdentity,
    CommunityTargets,
    TargetCandidate,
    TargetEvidenceError,
    compare_profiles,
)
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 17, 10, tzinfo=UTC)
A = str(UUID(int=10))
B = str(UUID(int=11))
AUTHOR_1 = AccountIdentity(101)
AUTHOR_2 = AccountIdentity(202)
AUTHOR_3 = AccountIdentity(303)
CHANNEL = CommunityIdentity(111, "CHANNEL", "CHANNEL")
CHANNEL_2 = CommunityIdentity(222, "CHANNEL", "CHANNEL")
DISCUSSION = CommunityIdentity(333, "GROUP", "CHANNEL")
GROUP = CommunityIdentity(444, "GROUP", "CHAT")
POST = TargetCandidate(CHANNEL, "COMMENT", 10)
POST_2 = TargetCandidate(CHANNEL, "COMMENT", 20)
POST_3 = TargetCandidate(CHANNEL_2, "COMMENT", 10)
ALIAS = TargetCandidate(DISCUSSION, "DISCUSSION", 30)


@pytest.fixture
def evidence():
    mem = MemoryRuntimeStateStore()
    return CommunityTargets(mem), mem


def observe(targets, account, target, *, read="ALLOWED", write="ALLOWED", at=NOW,
            expected=0, error_code=None):
    return targets.record_access(
        account, target, read_state=read, write_state=write, checked_at=at,
        expires_at=at + timedelta(hours=1), expected_revision=expected, error_code=error_code,
    )


def evaluate(targets, target=POST, author=AUTHOR_1, project=A, now=NOW):
    return targets.evaluate(project, author, target, now=now)


def restrict(targets, community=CHANNEL, *, scope="PROJECT", project=A, account=None,
             candidate=None, expires=None, source="HUMAN", reason="HUMAN_REJECTED"):
    return targets.record_restriction(
        restriction_id=uuid4(), scope=scope, community=community, project_id=project,
        account=account, candidate=candidate, source=source, reason_code=reason,
        observed_at=NOW, expires_at=expires,
    )


def test_access_is_stable_account_specific_format_post_specific_and_read_is_not_write(evidence):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST, write="UNKNOWN")
    observe(targets, AUTHOR_2, POST)
    assert evaluate(targets).reasons == ("write_unknown",)
    assert evaluate(targets, author=AUTHOR_2).allowed
    assert evaluate(targets, POST_2, AUTHOR_2).reasons == ("read_unknown", "write_unknown")
    targets.record_comment_alias(ALIAS, POST, verified=True)
    # Same underlying target but a separate route still needs own access proof.
    assert evaluate(targets, ALIAS, AUTHOR_2).reasons == ("read_unknown", "write_unknown")
    assert evaluate(targets, POST, AccountIdentity(202)).allowed  # no session or username in identity


def test_network_error_and_expiry_are_unknown_not_a_ban(evidence):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST)
    assert evaluate(targets).allowed
    assert evaluate(targets, now=NOW + timedelta(hours=2)).reasons == ("read_unknown", "write_unknown")
    observe(
        targets, AUTHOR_1, POST, read="DENIED", write="DENIED", error_code="NETWORK_ERROR",
        at=NOW + timedelta(minutes=1), expected=1,
    )
    assert evaluate(targets, now=NOW + timedelta(minutes=2)).reasons == ("read_unknown", "write_unknown")
    observe(targets, AUTHOR_2, POST)
    assert evaluate(targets, author=AUTHOR_2).allowed
    assert evaluate(targets, now=NOW - timedelta(seconds=1)).reasons == ("read_unknown", "write_unknown")


def test_cas_access_revision_and_old_observation_cannot_replace_newer(evidence):
    targets, mem = evidence
    observe(targets, AUTHOR_1, POST)
    next_at = NOW + timedelta(seconds=1)
    # Two distinct service instances use the same backend CAS, not a local lock.
    services = [CommunityTargets(mem), CommunityTargets(mem)]

    def attempt(service):
        try:
            observe(service, AUTHOR_1, POST, expected=1, at=next_at, write="DENIED")
            return True
        except TargetEvidenceError as exc:
            assert str(exc) == "stale_revision"
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(attempt, services)) == 1
    assert len(mem.list_namespace(ACCESS_NAMESPACE)) == 1
    assert evaluate(targets, now=next_at).reasons == ("write_denied",)
    before = deepcopy(mem._payloads)
    with pytest.raises(TargetEvidenceError, match="stale_revision"):
        observe(targets, AUTHOR_1, POST, expected=2, at=NOW)
    assert mem._payloads == before


def test_project_restriction_survives_reassignment_and_human_rejection_does_not_leak(evidence):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST)
    observe(targets, AUTHOR_2, POST)
    restriction = restrict(targets)
    assert not evaluate(targets).allowed
    assert evaluate(targets, author=AUTHOR_2).reasons == ("human_rejected", "project_restriction")
    assert evaluate(targets, author=AUTHOR_2, project=B).allowed
    # Refreshing access cannot overwrite the explicit rejection.
    observe(targets, AUTHOR_2, POST, expected=1, at=NOW + timedelta(seconds=1))
    assert not evaluate(targets, author=AUTHOR_2, now=NOW + timedelta(seconds=1)).allowed
    with pytest.raises(TargetEvidenceError, match="authorized_review_required"):
        targets.review_restriction(
            restriction["id"], expected_revision=1, authorized=False,
            reviewer_id=uuid4(), outcome="CLEAR_VERIFIED", reviewed_at=NOW,
        )
    with pytest.raises(TargetEvidenceError, match="stale_revision"):
        targets.review_restriction(
            restriction["id"], expected_revision=0, authorized=True,
            reviewer_id=uuid4(), outcome="CLEAR_VERIFIED", reviewed_at=NOW,
        )
    cleared = targets.review_restriction(
        restriction["id"], expected_revision=1, authorized=True,
        reviewer_id=uuid4(), outcome="CLEAR_VERIFIED", reviewed_at=NOW + timedelta(seconds=2),
    )
    assert cleared["revision"] == 2
    assert evaluate(targets, author=AUTHOR_2, now=NOW + timedelta(seconds=2)).allowed
    assert not evaluate(targets, author=AUTHOR_2, now=NOW + timedelta(seconds=1)).allowed


@pytest.mark.parametrize("scope", ["UNKNOWN", "PLATFORM"])
def test_global_restriction_and_expiry_requires_review(evidence, scope):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST)
    observe(targets, AUTHOR_2, POST)
    restrict(targets, scope=scope, project=None, source="PROVIDER", reason="WRITE_FORBIDDEN",
             expires=NOW + timedelta(seconds=1))
    blocked = evaluate(targets, author=AUTHOR_2, project=B, now=NOW + timedelta(minutes=1))
    assert not blocked.allowed
    assert f"{scope.lower()}_restriction" in blocked.reasons
    assert "restriction_review_required" in blocked.reasons


def test_account_ban_cannot_be_avoided_by_replacing_or_adding_an_author(evidence):
    targets, _ = evidence
    for author in (AUTHOR_1, AUTHOR_2, AUTHOR_3):
        observe(targets, author, POST)
    restrict(targets, scope="ACCOUNT", account=AUTHOR_1, source="PROVIDER",
             reason="ACCOUNT_BANNED_IN_COMMUNITY")
    assert evaluate(targets, author=AUTHOR_2).reasons == ("account_restriction",)
    assert evaluate(targets, author=AUTHOR_1, project=B).reasons == ("account_restriction",)
    # A different client independently and legitimately using someone else does
    # not inherit the first client's account ban.
    assert evaluate(targets, author=AUTHOR_2, project=B).allowed
    snapshot = targets.capture(B, [(AUTHOR_1, POST), (AUTHOR_2, POST)], as_of=NOW)
    comparison = compare_profiles(snapshot, AUTHOR_1, AUTHOR_2)
    assert not comparison.union and not comparison.added


@pytest.mark.parametrize("status,reason", [
    ("PROCESSED", "target_processed"), ("CLAIMED", "target_claimed"),
    ("UNKNOWN", "target_outcome_unknown"), ("HUMAN_REJECTED", "human_rejected"),
])
def test_history_before_alias_discovery_is_canonicalized_across_authors_and_formats(evidence, status, reason):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST)
    observe(targets, AUTHOR_2, ALIAS)
    targets.record_history(A, ALIAS, status=status, receipt_id=uuid4())
    assert "alias_unverified" in evaluate(targets, ALIAS, AUTHOR_2).reasons
    targets.record_comment_alias(ALIAS, POST, verified=True)
    assert targets.resolve(A, ALIAS).key == targets.resolve(A, POST).key
    assert reason in evaluate(targets).reasons
    assert reason in evaluate(targets, ALIAS, AUTHOR_2).reasons
    assert evaluate(targets, ALIAS, AUTHOR_2, project=B).allowed


def test_alias_specific_ban_before_mapping_applies_to_exact_origin_and_not_other_post(evidence):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST)
    observe(targets, AUTHOR_1, POST_2)
    restrict(targets, community=DISCUSSION, candidate=ALIAS, source="PROVIDER", reason="WRITE_FORBIDDEN")
    with pytest.raises(TargetEvidenceError, match="verified_alias_required"):
        targets.record_comment_alias(ALIAS, POST, verified=False)
    targets.record_comment_alias(ALIAS, POST, verified=True)
    assert evaluate(targets).reasons == ("project_restriction",)
    assert evaluate(targets, POST_2).allowed


def test_conflicting_alias_does_not_replace_prior_mapping_or_create_extra_target(evidence):
    targets, _ = evidence
    for candidate in (POST, POST_2, ALIAS):
        observe(targets, AUTHOR_1, candidate)
    targets.record_comment_alias(ALIAS, POST, verified=True)
    assert evaluate(targets, ALIAS).allowed
    conflict = targets.record_comment_alias(ALIAS, POST_2, verified=True)
    assert conflict["status"] == "CONFLICT"
    assert len(conflict["origins"]) == 2
    assert not evaluate(targets, ALIAS).allowed
    assert "alias_conflict" in evaluate(targets, POST).reasons
    assert "alias_conflict" in evaluate(targets, POST_2).reasons


def test_protocol_peers_distinct_and_surface_changes_do_not_erase_history(evidence):
    targets, _ = evidence
    # A basic group and a supergroup can have the same positive number.
    basic = CommunityIdentity(333, "GROUP", "CHAT")
    other_alias = TargetCandidate(basic, "DISCUSSION", 30)
    observe(targets, AUTHOR_1, ALIAS)
    observe(targets, AUTHOR_1, other_alias)
    targets.record_comment_alias(ALIAS, POST, verified=True)
    assert evaluate(targets, ALIAS).allowed
    assert evaluate(targets, other_alias).reasons == ("alias_unverified",)
    # The canonical protocol identity ignores mutable surface labels.
    assert CommunityIdentity(111, "GROUP", "CHANNEL").key == CHANNEL.key


def test_standalone_requires_stored_theme_approval_and_overlap_history(evidence):
    targets, _ = evidence
    theme = TargetCandidate(
        GROUP, "STANDALONE", theme_key="a" * 64, window_start=NOW,
        window_end=NOW + timedelta(hours=1), approved_theme=True,
    )
    observe(targets, AUTHOR_1, theme)
    assert evaluate(targets, theme).reasons == ("theme_unapproved",)
    targets.record_theme_approval(
        A, theme, reviewer_id=uuid4(), reviewed_at=NOW, authorized=True, expected_revision=0, approved=True,
    )
    assert evaluate(targets, theme).allowed
    assert not evaluate(targets, theme, project=B).allowed
    targets.record_history(A, theme, status="UNKNOWN", receipt_id=uuid4())
    revised = replace(theme, window_start=NOW + timedelta(minutes=1), window_end=NOW + timedelta(hours=2))
    observe(targets, AUTHOR_2, revised)
    targets.record_theme_approval(
        A, revised, reviewer_id=uuid4(), reviewed_at=NOW, authorized=True, expected_revision=0, approved=True,
    )
    assert "target_outcome_unknown" in evaluate(
        targets, revised, AUTHOR_2, now=NOW + timedelta(minutes=2),
    ).reasons
    assert "theme_window_inactive" in evaluate(targets, theme, now=NOW + timedelta(hours=2)).reasons


def test_comparison_is_pure_stable_deduplicated_and_from_same_snapshot(evidence, monkeypatch):
    targets, mem = evidence
    targets.record_comment_alias(ALIAS, POST, verified=True)
    for author, candidate in [(AUTHOR_1, POST), (AUTHOR_1, ALIAS), (AUTHOR_2, ALIAS), (AUTHOR_2, POST_2)]:
        observe(targets, author, candidate)
    pairs = [(AUTHOR_1, POST), (AUTHOR_1, ALIAS), (AUTHOR_2, ALIAS), (AUTHOR_2, POST_2), (AUTHOR_2, POST_3)]
    before = deepcopy(mem._payloads)

    def forbidden(*args, **kwargs):
        pytest.fail("comparison attempted to write state")

    with monkeypatch.context() as guard:
        for method in (
            "put", "delete", "put_if_absent", "replace_snapshots", "compare_and_swap", "insert_snapshots",
        ):
            guard.setattr(mem, method, forbidden)
        snapshot = targets.capture(A, pairs, as_of=NOW)
        reversed_snapshot = targets.capture(A, reversed(pairs), as_of=NOW)
        result = compare_profiles(snapshot, AUTHOR_1, AUTHOR_2)
        assert snapshot == reversed_snapshot and not result.execution_authorized
        first, second = targets.resolve(A, POST).key, targets.resolve(A, POST_2).key
    assert mem._payloads == before
    assert result.primary == (first,)
    assert result.intersection == (first,)
    assert result.added == (second,)
    assert set(result.union) == {first, second}
    assert result.exclusions[0].reasons == ("read_unknown", "write_unknown")
    restrict(targets, scope="PROJECT")
    assert compare_profiles(snapshot, AUTHOR_1, AUTHOR_2) == result
    assert not compare_profiles(targets.capture(A, pairs, as_of=NOW), AUTHOR_1, AUTHOR_2).union


def test_privacy_origin_project_history_and_restriction_do_not_expose_other_clients(evidence):
    targets, mem = evidence
    observe(targets, AUTHOR_1, POST)
    targets.record_history(B, POST, status="PROCESSED", receipt_id=uuid4())
    restrict(targets, project=B)
    # No other-project target history need be loaded, even internally.
    orig = mem.list_namespace

    def guarded(namespace, *, match=None):
        if namespace == "community_target_history_v1":
            assert match == {"project_id": A}
        return orig(namespace, match=match)

    mem.list_namespace = guarded
    assert evaluate(targets, project=A).allowed


def test_concurrent_alias_conflict_is_retained_not_dropped(evidence):
    targets, mem = evidence
    peers = [CommunityTargets(mem), CommunityTargets(mem)]

    def register(pair):
        service, origin = pair
        return service.record_comment_alias(ALIAS, origin, verified=True)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(register, zip(peers, (POST, POST_2), strict=True)))
    assert targets.resolve(A, ALIAS) is None
    assert "alias_conflict" in evaluate(targets, POST).reasons
    assert "alias_conflict" in evaluate(targets, POST_2).reasons


def test_unstructured_provider_errors_and_restriction_details_are_not_persisted(evidence):
    targets, mem = evidence
    before = deepcopy(mem._payloads)
    with pytest.raises(TargetEvidenceError, match="invalid_reason_code"):
        observe(targets, AUTHOR_1, POST, error_code="PRIVATE_PROVIDER_RESPONSE")
    with pytest.raises(TargetEvidenceError, match="invalid_reason_code"):
        restrict(targets, reason="PRIVATE_CLIENT_TEXT")
    assert mem._payloads == before


def test_unknown_scope_with_origin_project_is_not_assumed_project_only(evidence):
    targets, _ = evidence
    observe(targets, AUTHOR_1, POST)
    restrict(targets, scope="UNKNOWN", project=A, source="PROVIDER", reason="UNKNOWN_SCOPE")
    assert evaluate(targets, project=B).reasons == ("unknown_restriction",)


def test_overlapping_approved_standalone_windows_cannot_inflate_comparison(evidence):
    targets, _ = evidence
    first = TargetCandidate(
        GROUP, "STANDALONE", theme_key="b" * 64, window_start=NOW,
        window_end=NOW + timedelta(hours=1), approved_theme=True,
    )
    second = replace(first, window_end=NOW + timedelta(hours=2))
    for author, candidate in [(AUTHOR_1, first), (AUTHOR_2, second)]:
        observe(targets, author, candidate)
        targets.record_theme_approval(
            A, candidate, reviewer_id=uuid4(), reviewed_at=NOW,
            authorized=True, expected_revision=0, approved=True,
        )
    snapshot = targets.capture(A, [(AUTHOR_1, first), (AUTHOR_2, second)], as_of=NOW)
    assert all("theme_window_overlap" in row.reasons for row in snapshot.evaluations)
    assert not compare_profiles(snapshot, AUTHOR_1, AUTHOR_2).union


def test_access_evidence_ttl_cannot_be_unbounded(evidence):
    targets, _ = evidence
    with pytest.raises(TargetEvidenceError, match="invalid_access_observation"):
        targets.record_access(
            AUTHOR_1, POST, read_state="ALLOWED", write_state="ALLOWED",
            checked_at=NOW, expires_at=NOW + timedelta(days=365), expected_revision=0,
        )
