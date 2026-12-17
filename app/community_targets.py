"""P4 evidence-only account access, restriction memory and project target comparison.

A positive result means an observed candidate is not excluded by these saved
facts. It is not permission to publish, join, assign an account or reserve a
target. No provider, LLM or legacy customer worker is called.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import combinations
from uuid import UUID

from app.community_catalog import CommunityIdentity
from app.community_evidence_revision import mutate_evidence
from app.runtime_store import RuntimeStateStore

ACCESS_NAMESPACE = "community_account_access_v1"
RESTRICTION_NAMESPACE = "community_restriction_v1"
ALIAS_NAMESPACE = "community_comment_alias_v1"
HISTORY_NAMESPACE = "community_target_history_v1"
THEME_NAMESPACE = "community_theme_approval_v1"
# Conservative evidence-freshness policy; not a provider permission/limit.
MAX_ACCESS_AGE = timedelta(hours=24)
_FORMATS = {"COMMENT", "DISCUSSION", "STANDALONE"}
_ACCESS = {"ALLOWED", "DENIED", "UNKNOWN"}
_HISTORY = {"PROCESSED", "CLAIMED", "UNKNOWN", "HUMAN_REJECTED"}
_SCOPES = {"ACCOUNT", "PROJECT", "PLATFORM", "UNKNOWN"}
_ERROR_CODES = frozenset({
    "NETWORK_ERROR", "TIMEOUT", "PROVIDER_UNAVAILABLE", "ACCESS_UNKNOWN", "TECHNICAL_ERROR",
    "UNVERIFIED_ACCESS", "FLOOD_WAIT", "SESSION_UNAVAILABLE", "AUTHORIZATION_REQUIRED",
})
_RESTRICTION_CODES = frozenset({
    "HUMAN_REJECTED", "MODERATOR_REJECTED", "ACCOUNT_BANNED_IN_COMMUNITY", "ACCOUNT_BANNED",
    "WRITE_FORBIDDEN", "JOIN_FORBIDDEN", "PROJECT_RESTRICTION", "PLATFORM_RESTRICTION",
    "UNKNOWN_SCOPE", "POLICY_RESTRICTED", "COMMUNITY_FORBIDDEN", "ACCESS_REVOKED",
    "MIGRATED_RESTRICTION", "VERIFIED_RESTRICTION",
})
_OPAQUE = re.compile(r"[0-9a-f]{64}\Z")


class TargetEvidenceError(ValueError):
    """Safe, stable evidence contract or optimistic revision error."""


def _id(value: str | UUID) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise TargetEvidenceError("invalid_scope_id") from None


def _now(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise TargetEvidenceError("aware_time_required")
    return value.astimezone(UTC)


def _when(value: datetime) -> str:
    return _now(value).isoformat()


def _at(value: str) -> datetime:
    return _now(datetime.fromisoformat(value))


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _code(value: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise TargetEvidenceError("invalid_reason_code")
    return value


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    native_account_id: int
    platform: str = "TELEGRAM"

    def __post_init__(self):
        if self.platform != "TELEGRAM" or not _positive(self.native_account_id):
            raise TargetEvidenceError("verified_account_id_required")

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.native_account_id}"


@dataclass(frozen=True, slots=True)
class TargetCandidate:
    community: CommunityIdentity
    format: str
    post_id: int | None = None
    theme_key: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    approved_theme: bool = False

    def __post_init__(self):
        if not isinstance(self.community, CommunityIdentity) or self.format not in _FORMATS:
            raise TargetEvidenceError("verified_target_required")
        if type(self.approved_theme) is not bool:
            raise TargetEvidenceError("invalid_theme_approval")
        if self.format in {"COMMENT", "DISCUSSION"}:
            expected_kind = "CHANNEL" if self.format == "COMMENT" else "GROUP"
            if self.community.kind != expected_kind or not _positive(self.post_id) or any(
                field is not None for field in (self.theme_key, self.window_start, self.window_end)
            ):
                raise TargetEvidenceError("verified_post_required")
        elif (
            self.community.kind != "GROUP" or self.post_id is not None
            or not isinstance(self.theme_key, str) or not _OPAQUE.fullmatch(self.theme_key)
            or self.window_start is None or self.window_end is None
            or _now(self.window_start) >= _now(self.window_end)
        ):
            raise TargetEvidenceError("approved_theme_window_required")

    @property
    def key(self) -> str:
        if self.format == "STANDALONE":
            return (
                f"{self.community.key}:{self.format}:{self.theme_key}:"
                f"{_when(self.window_start)}:{_when(self.window_end)}"
            )
        return f"{self.community.key}:{self.format}:{self.post_id}"


@dataclass(frozen=True, slots=True)
class TargetKey:
    project_id: str
    community: CommunityIdentity
    kind: str
    post_id: int | None = None
    theme_key: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None

    @property
    def key(self) -> str:
        if self.kind == "POST":
            return f"{self.project_id}:{self.community.key}:POST:{self.post_id}"
        return (
            f"{self.project_id}:{self.community.key}:STANDALONE:{self.theme_key}:"
            f"{_when(self.window_start)}:{_when(self.window_end)}"
        )


@dataclass(frozen=True, slots=True)
class TargetEligibility:
    account: AccountIdentity
    candidate: TargetCandidate
    target: TargetKey | None
    allowed: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TargetSnapshot:
    project_id: str
    as_of: datetime
    evaluations: tuple[TargetEligibility, ...]
    execution_authorized: bool = False


@dataclass(frozen=True, slots=True)
class TargetComparison:
    primary: tuple[str, ...]
    secondary: tuple[str, ...]
    intersection: tuple[str, ...]
    union: tuple[str, ...]
    added: tuple[str, ...]
    exclusions: tuple[TargetEligibility, ...]
    execution_authorized: bool = False


def _community(identity: CommunityIdentity) -> dict:
    if not isinstance(identity, CommunityIdentity):
        raise TargetEvidenceError("verified_community_required")
    return asdict(identity)


def _candidate(candidate: TargetCandidate) -> dict:
    row = asdict(candidate)
    for field in ("window_start", "window_end"):
        if row[field] is not None:
            row[field] = _when(row[field])
    return row


def _restore(row: dict) -> TargetCandidate:
    value = deepcopy(row)
    value["community"] = CommunityIdentity(**value["community"])
    for field in ("window_start", "window_end"):
        if value[field] is not None:
            value[field] = _at(value[field])
    return TargetCandidate(**value)


def _alias_key(candidate: TargetCandidate) -> str:
    return f"{candidate.community.key}:{candidate.post_id}"


def _resolve(project: str, candidate: TargetCandidate, aliases: dict) -> TargetKey | None:
    if candidate.format == "STANDALONE":
        if not candidate.approved_theme:
            return None
        return TargetKey(
            project, candidate.community, "STANDALONE", theme_key=candidate.theme_key,
            window_start=_now(candidate.window_start), window_end=_now(candidate.window_end),
        )
    if candidate.format == "COMMENT":
        return TargetKey(project, candidate.community, "POST", candidate.post_id)
    alias = aliases.get(_alias_key(candidate))
    if alias is None or alias["status"] != "VERIFIED":
        return None
    origin = _restore(alias["origins"][0])
    return TargetKey(project, origin.community, "POST", origin.post_id)


def _overlap(a: TargetKey, b: TargetKey) -> bool:
    if a.project_id != b.project_id or a.community.key != b.community.key or a.kind != b.kind:
        return False
    if a.kind == "POST":
        return a.post_id == b.post_id
    return (
        a.theme_key == b.theme_key and a.window_start < b.window_end and b.window_start < a.window_end
    )


def _ambiguous_theme_keys(targets: Iterable[TargetKey]) -> set[str]:
    # Multiple overlapping windows for the same approved theme are not
    # evidence of extra distinct work. Require a single unambiguous window.
    unique = {target.key: target for target in targets if target.kind == "STANDALONE"}
    return {
        key for a, b in combinations(unique.values(), 2) if _overlap(a, b)
        for key in (a.key, b.key)
    }


def _possible_targets(project: str, candidate: TargetCandidate, aliases: dict) -> tuple[TargetKey, ...]:
    canonical = _resolve(project, candidate, aliases)
    if canonical is not None:
        return (canonical,)
    if candidate.format == "DISCUSSION":
        row = aliases.get(_alias_key(candidate))
        if row is not None:
            return tuple(
                _resolve(project, _restore(origin), aliases) for origin in row["origins"]
            )
    if candidate.format == "STANDALONE":
        # Historical or prohibited theme records must survive loss of approval.
        return (TargetKey(
            project, candidate.community, "STANDALONE", theme_key=candidate.theme_key,
            window_start=_now(candidate.window_start), window_end=_now(candidate.window_end),
        ),)
    return ()


def _matching(project, candidate, target, row, aliases):
    saved = _restore(row)
    if saved.key == candidate.key:
        return True
    return target is not None and any(
        _overlap(target, possible) for possible in _possible_targets(project, saved, aliases)
    )


def _context_peers(project, candidate, target, aliases):
    peers = {candidate.community.key}
    if target is not None:
        peers.add(target.community.key)
        if target.kind == "POST":
            for alias in aliases.values():
                origins = [_resolve(project, _restore(origin), aliases) for origin in alias["origins"]]
                if any(_overlap(target, original) for original in origins):
                    peers.add(_restore(alias["discussion"]).community.key)
    return peers


def compare_profiles(
    snapshot: TargetSnapshot, primary: AccountIdentity, secondary: AccountIdentity,
) -> TargetComparison:
    """One vs two profiles on the same evidence. Never authorizes either."""
    if primary.key == secondary.key:
        raise TargetEvidenceError("distinct_accounts_required")

    def keys(account):
        return {
            item.target.key for item in snapshot.evaluations
            if item.account.key == account.key and item.allowed and item.target is not None
        }

    first, second = keys(primary), keys(secondary)
    selected = {primary.key, secondary.key}
    # A panel cannot rely on a different selected account to work around an
    # explicit account ban, including a ban learned in another project.
    barred = {
        item.target.key for item in snapshot.evaluations
        if item.account.key in selected and item.target is not None and "account_restriction" in item.reasons
    }
    barred.update(_ambiguous_theme_keys(
        item.target for item in snapshot.evaluations
        if item.account.key in selected and item.target is not None
    ))
    first -= barred
    second -= barred
    rejected = tuple(
        item for item in snapshot.evaluations if item.account.key in selected and not item.allowed
    )
    return TargetComparison(
        tuple(sorted(first)), tuple(sorted(second)), tuple(sorted(first & second)),
        tuple(sorted(first | second)), tuple(sorted(second - first)), rejected,
    )


class CommunityTargets:
    def __init__(self, store: RuntimeStateStore):
        self.store = store

    @staticmethod
    def _access_key(account: AccountIdentity, candidate: TargetCandidate) -> str:
        return f"{account.key}:{candidate.key}"

    def record_access(
        self, account: AccountIdentity, candidate: TargetCandidate, *,
        read_state: str, write_state: str, checked_at: datetime, expires_at: datetime,
        expected_revision: int, error_code: str | None = None,
    ) -> dict:
        """Persist technical observation only; never overwrite restriction memory."""
        if (
            read_state not in _ACCESS or write_state not in _ACCESS
            or not timedelta(0) < _now(expires_at) - _now(checked_at) <= MAX_ACCESS_AGE
        ):
            raise TargetEvidenceError("invalid_access_observation")
        if error_code is not None:
            _code(error_code, _ERROR_CODES)
            # A failed check cannot establish permission or explicit prohibition.
            read_state = write_state = "UNKNOWN"
        if type(expected_revision) is not int or expected_revision < 0:
            raise TargetEvidenceError("invalid_revision")
        key = self._access_key(account, candidate)
        old = self.store.get(ACCESS_NAMESPACE, key)
        actual = old["revision"] if old else 0
        if actual != expected_revision or old is not None and _at(old["checked_at"]) >= _now(checked_at):
            raise TargetEvidenceError("stale_revision")
        row = {
            "key": key, "account_key": account.key, "candidate_key": candidate.key,
            "read_state": read_state, "write_state": write_state, "error_code": error_code,
            "checked_at": _when(checked_at), "expires_at": _when(expires_at), "revision": actual + 1,
        }
        if not mutate_evidence(self.store, [(ACCESS_NAMESPACE, key, old, row)]):
            raise TargetEvidenceError("stale_revision")
        return deepcopy(row)

    def record_comment_alias(
        self, discussion: TargetCandidate, origin: TargetCandidate, *, verified: bool,
    ) -> dict:
        """Only adapter-verified exact discussion message↔origin channel post."""
        if verified is not True or discussion.format != "DISCUSSION" or origin.format != "COMMENT":
            raise TargetEvidenceError("verified_alias_required")
        key = _alias_key(discussion)
        for _ in range(3):
            old = self.store.get(ALIAS_NAMESPACE, key)
            if old and any(_restore(item).key == origin.key for item in old["origins"]):
                return deepcopy(old)
            row = {
                "key": key, "discussion": _candidate(discussion),
                "origins": [*(old["origins"] if old else []), _candidate(origin)],
                "status": "CONFLICT" if old else "VERIFIED", "revision": old["revision"] + 1 if old else 1,
            }
            # If two verified observations conflict concurrently, retain both
            # rather than silently accepting whichever reached the store first.
            if mutate_evidence(self.store, [(ALIAS_NAMESPACE, key, old, row)]):
                return deepcopy(row)
        raise TargetEvidenceError("stale_revision")

    def record_restriction(
        self, *, restriction_id: UUID | str, scope: str, community: CommunityIdentity,
        reason_code: str, source: str, observed_at: datetime, project_id: UUID | str | None = None,
        account: AccountIdentity | None = None, candidate: TargetCandidate | None = None,
        expires_at: datetime | None = None,
    ) -> dict:
        """Append explicit restriction evidence. Expiry requests review, not clearance."""
        if scope not in _SCOPES or source not in {"HUMAN", "PROVIDER", "VERIFIED_MIGRATION"}:
            raise TargetEvidenceError("invalid_restriction")
        if scope == "ACCOUNT" and (account is None or project_id is None):
            # The originating project must not retry through another account.
            raise TargetEvidenceError("restriction_project_and_account_required")
        if scope == "PROJECT" and (project_id is None or account is not None):
            raise TargetEvidenceError("restriction_project_required")
        if scope == "PLATFORM" and (project_id is not None or account is not None):
            raise TargetEvidenceError("invalid_platform_scope")
        if scope == "UNKNOWN" and account is not None:
            raise TargetEvidenceError("unknown_scope_must_not_guess_account")
        if candidate is not None and candidate.community.key != community.key:
            raise TargetEvidenceError("restriction_target_mismatch")
        if expires_at is not None and _now(expires_at) <= _now(observed_at):
            raise TargetEvidenceError("invalid_restriction_expiry")
        key = _id(restriction_id)
        row = {
            "id": key, "scope": scope, "community": _community(community),
            "community_key": community.key, "project_id": _id(project_id) if project_id else None,
            "account_key": account.key if account else None,
            "candidate": _candidate(candidate) if candidate else None,
            "reason_code": _code(reason_code, _RESTRICTION_CODES),
            "source": source, "observed_at": _when(observed_at),
            "expires_at": _when(expires_at) if expires_at else None, "status": "ACTIVE", "revision": 1,
        }
        if not mutate_evidence(self.store, [(RESTRICTION_NAMESPACE, key, None, row)]):
            old = self.store.get(RESTRICTION_NAMESPACE, key)
            # Exact replay of original observation never reactivates/clears it.
            if old and all(old.get(field) == value for field, value in row.items()
                           if field not in {"status", "revision"}):
                return deepcopy(old)
            raise TargetEvidenceError("restriction_conflict")
        return deepcopy(row)

    def review_restriction(
        self, restriction_id: UUID | str, *, expected_revision: int, authorized: bool,
        reviewer_id: UUID | str, outcome: str, reviewed_at: datetime,
    ) -> dict:
        """Only explicit authorized, revision-checked review can clear a restriction."""
        if authorized is not True or outcome != "CLEAR_VERIFIED":
            raise TargetEvidenceError("authorized_review_required")
        key = _id(restriction_id)
        old = self.store.get(RESTRICTION_NAMESPACE, key)
        if (
            type(expected_revision) is not int or old is None or old["revision"] != expected_revision
            or old["status"] != "ACTIVE" or _now(reviewed_at) < _at(old["observed_at"])
        ):
            raise TargetEvidenceError("stale_revision")
        row = {
            **old, "status": "CLEARED", "revision": old["revision"] + 1,
            "reviewed_by": _id(reviewer_id), "reviewed_at": _when(reviewed_at), "review_outcome": outcome,
        }
        if not mutate_evidence(self.store, [(RESTRICTION_NAMESPACE, key, old, row)]):
            raise TargetEvidenceError("stale_revision")
        return deepcopy(row)

    def record_history(
        self, project_id: UUID | str, candidate: TargetCandidate, *, status: str, receipt_id: UUID | str,
    ) -> dict:
        """Remember a historical receipt; not a target claim or execution reservation."""
        if status not in _HISTORY:
            raise TargetEvidenceError("invalid_history_status")
        project = _id(project_id)
        key = f"{project}:{_id(receipt_id)}"
        row = {"project_id": project, "candidate": _candidate(candidate), "status": status, "key": key}
        if not mutate_evidence(self.store, [(HISTORY_NAMESPACE, key, None, row)]):
            old = self.store.get(HISTORY_NAMESPACE, key)
            if old != row:
                raise TargetEvidenceError("history_conflict")
        return deepcopy(row)

    def record_theme_approval(
        self, project_id: UUID | str, candidate: TargetCandidate, *,
        reviewer_id: UUID | str, reviewed_at: datetime, authorized: bool,
        expected_revision: int, approved: bool,
    ) -> dict:
        """An explicit review of a theme/window, not authorization to act."""
        if (
            authorized is not True or type(approved) is not bool or candidate.format != "STANDALONE"
            or type(expected_revision) is not int or expected_revision < 0
        ):
            raise TargetEvidenceError("authorized_review_required")
        project = _id(project_id)
        key = _fingerprint([project, candidate.key])
        old = self.store.get(THEME_NAMESPACE, key)
        actual = old["revision"] if old else 0
        if actual != expected_revision or old and _at(old["reviewed_at"]) > _now(reviewed_at):
            raise TargetEvidenceError("stale_revision")
        row = {
            "key": key, "project_id": project, "candidate_key": candidate.key,
            "reviewed_by": _id(reviewer_id), "reviewed_at": _when(reviewed_at),
            "approved": approved, "revision": actual + 1,
        }
        if not mutate_evidence(self.store, [(THEME_NAMESPACE, key, old, row)]):
            raise TargetEvidenceError("stale_revision")
        return deepcopy(row)

    def _theme_approved(self, project: str, candidate: TargetCandidate, now: datetime) -> bool:
        row = self.store.get(THEME_NAMESPACE, _fingerprint([project, candidate.key]))
        return bool(row and row["approved"] is True and _at(row["reviewed_at"]) <= now)

    def _aliases(self):
        return {row["key"]: deepcopy(row) for row in self.store.list_namespace(ALIAS_NAMESPACE)}

    def resolve(self, project_id: UUID | str, candidate: TargetCandidate) -> TargetKey | None:
        project = _id(project_id)
        if candidate.format == "STANDALONE":
            # Resolving a key is only an internal identity operation. The
            # time-bound approval is checked by evaluate/capture.
            if not candidate.approved_theme:
                return None
        return _resolve(project, candidate, self._aliases())

    def capture(
        self, project_id: UUID | str, candidates: Iterable[tuple[AccountIdentity, TargetCandidate]],
        *, as_of: datetime,
    ) -> TargetSnapshot:
        project, now = _id(project_id), _now(as_of)
        pairs = sorted(set(candidates), key=lambda pair: (pair[0].key, pair[1].key, repr(pair[1])))
        account_keys = {pair[0].key for pair in pairs}
        aliases = self._aliases()
        themes = {
            candidate.key: self._theme_approved(project, candidate, now)
            for _, candidate in pairs if candidate.format == "STANDALONE"
        }
        history = deepcopy(self.store.list_namespace(HISTORY_NAMESPACE, match={"project_id": project}))
        # Read scope rows, not other clients' project history. Account restriction
        # on this real account remains relevant regardless of old project.
        restrictions_by_id = {}
        scopes = [
            {"scope": "PLATFORM"}, {"scope": "UNKNOWN"}, {"project_id": project},
            *({"account_key": account.key} for account in {pair[0] for pair in pairs}),
        ]
        for match in scopes:
            for row in self.store.list_namespace(RESTRICTION_NAMESPACE, match=match):
                if (
                    row["scope"] in {"ACCOUNT", "PLATFORM", "UNKNOWN"}
                    or row["project_id"] in (None, project)
                ):
                    restrictions_by_id[row["id"]] = deepcopy(row)
        accesses = {
            self._access_key(account, candidate): self.store.get(
                ACCESS_NAMESPACE, self._access_key(account, candidate),
            )
            for account, candidate in pairs
        }
        ambiguous_themes = _ambiguous_theme_keys(
            target for _, candidate in pairs
            if (target := _resolve(project, candidate, aliases)) is not None
        )
        evaluations = []
        for account, candidate in pairs:
            target = _resolve(project, candidate, aliases)
            reasons = []
            if target is None:
                reasons.append("alias_unverified" if candidate.format == "DISCUSSION" else "theme_unapproved")
            elif target.kind == "STANDALONE":
                if not themes.get(candidate.key):
                    reasons.append("theme_unapproved")
                if target.key in ambiguous_themes:
                    reasons.append("theme_window_overlap")
                if not target.window_start <= now < target.window_end:
                    reasons.append("theme_window_inactive")
            if target is not None and target.kind == "POST" and any(
                alias["status"] == "CONFLICT" and any(
                    _overlap(target, _resolve(project, _restore(origin), aliases))
                    for origin in alias["origins"]
                )
                for alias in aliases.values()
            ):
                reasons.append("alias_conflict")

            access = accesses[self._access_key(account, candidate)]
            if (
                access is None or not _at(access["checked_at"]) <= now < _at(access["expires_at"])
                or _at(access["expires_at"]) - _at(access["checked_at"]) > MAX_ACCESS_AGE
            ):
                reasons.extend(("read_unknown", "write_unknown"))
            else:
                for action in ("read", "write"):
                    state = access[f"{action}_state"]
                    if state != "ALLOWED":
                        reasons.append(f"{action}_{state.lower()}")

            peers = _context_peers(project, candidate, target, aliases)
            for row in restrictions_by_id.values():
                # A historical snapshot must not use a future clearance.
                if row["status"] == "CLEARED" and _at(row["reviewed_at"]) <= now:
                    continue
                if (
                    row["scope"] == "ACCOUNT" and row["account_key"] not in account_keys
                    and row["project_id"] != project
                ):
                    continue
                if row["candidate"] is not None:
                    if not _matching(project, candidate, target, row["candidate"], aliases):
                        continue
                elif row["community_key"] not in peers:
                    continue
                reason = f"{row['scope'].lower()}_restriction"
                reasons.append(reason)
                if row["source"] == "HUMAN":
                    reasons.append("human_rejected")
                if row["expires_at"] is not None and _at(row["expires_at"]) <= now:
                    reasons.append("restriction_review_required")

            for row in history:
                if _matching(project, candidate, target, row["candidate"], aliases):
                    reasons.append({
                        "PROCESSED": "target_processed", "CLAIMED": "target_claimed",
                        "UNKNOWN": "target_outcome_unknown", "HUMAN_REJECTED": "human_rejected",
                    }[row["status"]])
            evaluations.append(TargetEligibility(
                account, candidate, target, not reasons, tuple(sorted(set(reasons))),
            ))
        return TargetSnapshot(project, now, tuple(evaluations))

    def evaluate(
        self, project_id: UUID | str, account: AccountIdentity, candidate: TargetCandidate, *, now: datetime,
    ) -> TargetEligibility:
        return self.capture(project_id, [(account, candidate)], as_of=now).evaluations[0]
