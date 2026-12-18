"""P6 isolated lifecycle: versioned synthetic profile, pause, release, quarantine.

No HTTP handler, worker, external provider, LLM, money or production mutation.
ACTIVE is a synthetic readback result, never execution authorization. P7 must
still implement the actual publication/approval/ledger and customer route gates.
"""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from app.project_profile_allocation import ALLOCATION_DECISION_NAMESPACE
from app.project_profile_assignments import (
    BINDINGS,
    CLAIMS,
    DEFICITS,
    LIFECYCLE_GATE,
    SCOPES,
    AssignmentError,
    ProfileAssignments,
    ProfileBinding,
    _sha,
    _uid,
    _when,
    scope_open,
)
from app.project_profile_strategy import StrategyRequirement, resolve_strategy_context
from app.project_profile_synthetic import (
    OWNED_COLLECTIONS,
    SYNTHETIC_PROFILES,
    SyntheticProfile,
    SyntheticProfileError,
    SyntheticProfileProvider,
    synthetic_url,
)
from app.runtime_store import SnapshotChange

VERSIONS = "profile_lifecycle_versions_v1"
ATTRIBUTION = "profile_lifecycle_attribution_v1"
CLOSED = "profile_lifecycle_closed_v1"
QUARANTINE = "profile_lifecycle_quarantine_v1"
NOTICES = "profile_lifecycle_notices_v1"
PAUSE_REASONS = frozenset({"TELEGRAM", "PROJECT", "FUNDS"})
PROFILE_FIELDS = frozenset(
    {"display_name", "bio", "username", "avatar_sha256", "gallery", "stories", "links"}
)
_ACTIVE_STATES = frozenset({"RESERVED", "PREPARING", "ACTIVE", "PAUSED"})


class LifecycleError(AssignmentError):
    """Stable reason code only."""


def _ts(value: str) -> datetime:
    return _when(datetime.fromisoformat(value))


def _key(binding: dict) -> str:
    return f"{binding['id']}:{binding['generation']}"


def _new_binding(row: dict, status: str, now: datetime) -> dict:
    return {
        **row,
        "status": status,
        "revision": row["revision"] + 1,
        "updated_at": now.isoformat(),
        "execution_authorized": False,
    }


def _gate(scope: dict | None) -> dict:
    return deepcopy(
        (scope or {}).get(
            LIFECYCLE_GATE,
            {
                "reasons": [],
                "pause": None,
                "disabled": False,
                "deleted": False,
                "min_allocation_revision": 0,
                "changed_at": None,
            },
        )
    )


@dataclass(frozen=True, slots=True)
class PausePolicy:
    hold_days: int = 14
    warning_days: tuple[int, ...] = (11, 13)

    def __post_init__(self):
        if (
            type(self.hold_days) is not int
            or not 1 <= self.hold_days <= 366
            or not isinstance(self.warning_days, tuple)
            or any(type(i) is not int or not 0 < i < self.hold_days for i in self.warning_days)
            or tuple(sorted(set(self.warning_days))) != self.warning_days
        ):
            raise LifecycleError("invalid_pause_policy")


@dataclass(frozen=True, slots=True)
class ProfileDraft:
    """Reviewed synthetic rendering of the current product/segment/strategy.

    Only explicitly approved changed fields can be applied, including stories.
    The destination is a reviewed synthetic URL, never a real CTA.
    """

    project_id: str
    product_id: str
    plan_revision: int
    strategy_id: str
    strategy_revision: int
    reviewer_id: str
    destination: str
    display_name: str
    bio: str
    username: str | None = None
    avatar_sha256: str | None = None
    stories: tuple[str, ...] = ()
    approved_fields: tuple[str, ...] = ("display_name", "bio", "links")


@dataclass(frozen=True, slots=True)
class ResumeReview:
    project_id: str
    scope_revision: int
    reviewer_id: str
    checked_at: datetime
    valid_until: datetime
    rights_verified: bool
    funds_verified: bool


class ProfileLifecycle:
    def __init__(self, assignments: ProfileAssignments, *, policy: PausePolicy = PausePolicy()):
        self.assignments = assignments
        self.store = assignments.store
        self.provider = SyntheticProfileProvider(self.store)
        self.policy = policy

    def scope(self, project_id: str) -> dict:
        project = _uid(project_id)
        row = self.store.get(SCOPES, project)
        return {"project_id": project, "revision": (row or {}).get("revision", 0), **_gate(row)}

    def _scope(self, project: str, now: datetime, expected: int | None = None):
        change = self.assignments._scope(project)
        old = change[2]
        if expected is not None and (type(expected) is not int or (old or {}).get("revision", 0) != expected):
            raise LifecycleError("scope_revision_changed")
        gate = _gate(old)
        if gate.get("changed_at") and now < _ts(gate["changed_at"]):
            raise LifecycleError("clock_regressed")
        return change

    def _with_gate(self, change, gate, now):
        return (*change[:3], {**change[3], LIFECYCLE_GATE: {**gate, "changed_at": now.isoformat()}})

    def _binding(self, project, binding_id, generation, revision, now):
        project, binding_id, generation = map(_uid, (project, binding_id, generation))
        row, native = self.assignments._binding(project, binding_id)
        if (
            row["generation"] != generation
            or type(revision) is not int
            or row["revision"] != revision
            or now < _ts(row["updated_at"])
        ):
            raise LifecycleError("binding_revision_changed")
        return row, native

    def _commit(self, changes: list[SnapshotChange]):
        unique = {}
        for change in changes:
            key = change[:2]
            if key in unique and unique[key] != change:
                raise LifecycleError("incompatible_snapshot_guards")
            unique[key] = change
        if not self.store.replace_snapshots(list(unique.values())):
            raise LifecycleError("lifecycle_conflict")

    def _require_open(self, scope):
        if not scope_open(scope[2]):
            raise LifecycleError("project_scope_stopped")

    def _ready(self, row, native, now):
        ready = self.assignments._read_ready(row["account_id"], row["role"], now)
        if not ready or ready[0].identity.key != native:
            raise LifecycleError("session_or_account_unverified")
        return ready[1]

    def _current_plan(self, row, now, *, execution_recheck=False):
        try:
            context = resolve_strategy_context(
                self.store,
                row["project_id"],
                row["segment_id"],
                now=now,
                expected_plan_revision=row["plan_revision"], execution_recheck=execution_recheck,
            )
            if context.product_id != row["product_id"]:
                raise LifecycleError("profile_scope_changed")
            requirement = StrategyRequirement(
                **{**row["requirement"], "formats": tuple(row["requirement"]["formats"])}
            )
            version, guards = self.assignments._strategy(
                context, row["strategy_id"], row["strategy_revision"], requirement, now,
                execution_recheck=execution_recheck,
            )
            self.assignments._plan_period(context, now)
            return context, version, guards
        except (ValueError, KeyError, TypeError):
            raise LifecycleError("strategy_or_plan_stale") from None

    def _journal(self, row):
        version = self.store.get(VERSIONS, _key(row))
        if version and (
            any(version.get(k) != row[k] for k in ("project_id", "product_id", "generation"))
            or version.get("binding_id") != row["id"]
            or version.get("native_key") != self._native(row)
        ):
            raise LifecycleError("profile_scope_changed")
        return deepcopy(version)

    def _retire(self, version):
        if not version or not version.get("token"):
            return []
        token = version["token"]
        old = self.store.get(ATTRIBUTION, token)
        if (
            not old
            or old["generation"] != version["generation"]
            or old["binding_id"] != version["binding_id"]
        ):
            raise LifecycleError("attribution_scope_changed")
        if old["status"] not in {"PENDING", "ACTIVE"}:
            return []
        new = {**old, "status": "RETIRED" if old["status"] == "ACTIVE" else "VOID"}
        return [(ATTRIBUTION, token, old, new)]

    def _quarantine(self, row, native, scope, reason, now, *, guards=()):
        version = self._journal(row)
        key = _key(row)
        old = self.store.get(QUARANTINE, key)
        new = {
            "binding_id": row["id"],
            "generation": row["generation"],
            "project_id": row["project_id"],
            "reason": reason,
            "observed_at": now.isoformat(),
            "revision": (old or {}).get("revision", 0) + 1,
            "reviewed_by": None,
            "execution_authorized": False,
        }
        stopped = _new_binding(row, "QUARANTINED", now)
        changes = [
            scope,
            *guards,
            (BINDINGS, native, row, stopped),
            (QUARANTINE, key, old, new),
            *self._retire(version),
        ]
        self._commit(changes)
        return ProfileBinding.parse(stopped)

    def _provider_row(self, native):
        try:
            return self.provider.read(native)
        except (SyntheticProfileError, KeyError, TypeError, ValueError):
            raise LifecycleError("synthetic_profile_unverified") from None

    def prepare(self, project_id, binding_id, *, generation, revision, draft: ProfileDraft, now):
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        self._require_open(scope)
        if row["status"] != "RESERVED" or self._journal(row):
            raise LifecycleError("profile_not_reserved")
        if any(
            item["binding_id"] == row["id"] and item["status"] in {"RESERVED", "UNKNOWN"}
            for item in self.store.list_namespace(CLAIMS, match={"project_id": row["project_id"]})
        ):
            raise LifecycleError("binding_busy")
        pool_guards = self._ready(row, native, now)
        context, strategy, guards = self._current_plan(row, now)
        decision, allocation_guards = self.assignments._approved(context, strategy, now)
        if decision["revision"] != row["allocation_revision"]:
            raise LifecycleError("allocation_revision_changed")
        if (
            not isinstance(draft, ProfileDraft)
            or _uid(draft.project_id) != row["project_id"]
            or _uid(draft.product_id) != row["product_id"]
            or type(draft.plan_revision) is not int
            or draft.plan_revision != row["plan_revision"]
            or _uid(draft.strategy_id) != row["strategy_id"]
            or type(draft.strategy_revision) is not int
            or draft.strategy_revision != row["strategy_revision"]
            or not isinstance(draft.bio, str)
            or not isinstance(draft.stories, tuple)
            or not isinstance(draft.approved_fields, tuple)
            or not all(isinstance(field, str) for field in draft.approved_fields)
            or not set(draft.approved_fields) <= PROFILE_FIELDS
        ):
            raise LifecycleError("profile_review_mismatch")
        reviewer = _uid(draft.reviewer_id)
        destination = synthetic_url(draft.destination)
        provider = self._provider_row(native)
        if provider is None:
            raise LifecycleError("synthetic_profile_required")
        if provider["current"] != provider["neutral"]:
            return self._quarantine(
                row,
                native,
                scope,
                "neutral_profile_conflict",
                now,
                guards=[(SYNTHETIC_PROFILES, native, provider, provider)],
            )
        baseline = SyntheticProfile.parse(provider["neutral"])
        token = uuid4().hex
        marker = f"https://p.invalid/p/{token}"
        desired = SyntheticProfile(
            display_name=draft.display_name,
            bio=f"{draft.bio.strip()} {marker}".strip(),
            username=draft.username if draft.username is not None else baseline.username,
            avatar_sha256=draft.avatar_sha256 if draft.avatar_sha256 is not None else baseline.avatar_sha256,
            gallery=tuple(
                dict.fromkeys((*baseline.gallery, *((draft.avatar_sha256,) if draft.avatar_sha256 else ())))
            ),
            stories=tuple(dict.fromkeys((*baseline.stories, *draft.stories))),
            links=(*baseline.links, marker),
            pins=baseline.pins,
            materials=baseline.materials,
            comments=baseline.comments,
            memberships=baseline.memberships,
            permissions=baseline.permissions,
            dialog_links=baseline.dialog_links,
        ).payload()
        changed = sorted(k for k, value in desired.items() if baseline.payload()[k] != value)
        if not set(changed) <= set(draft.approved_fields):
            raise LifecycleError("profile_fields_not_approved")
        key = _key(row)
        generation = row["generation"]
        version = {
            "binding_id": row["id"],
            "generation": generation,
            "project_id": row["project_id"],
            "product_id": row["product_id"],
            "native_key": native,
            "profile_version": 1,
            "plan_revision": row["plan_revision"],
            "strategy_id": row["strategy_id"],
            "strategy_revision": row["strategy_revision"],
            "goal_revision": context.goal_revision,
            "reviewed_by": reviewer,
            "reviewed_at": now.isoformat(),
            "changed_fields": changed,
            "approved_fields": sorted(set(draft.approved_fields)),
            "input_digest": context.input_digest,
            "baseline": baseline.payload(),
            "approved_profile": deepcopy(desired),
            "expected": desired,
            "token": token,
            "approval_digest": _sha([key, context.input_digest, desired, changed, destination, reviewer]),
            "provider_revision": provider["revision"],
            "phase": "PREPARED",
            "owned": [],
            "execution_authorized": False,
        }
        attribution = {
            "token": token,
            "binding_id": row["id"],
            "generation": generation,
            "native_key": native,
            "project_id": row["project_id"],
            "product_id": row["product_id"],
            "goal_revision": context.goal_revision,
            "destination": destination,
            "profile_version": 1,
            "status": "PENDING",
        }
        next_row = _new_binding(row, "PREPARING", now)
        self._commit(
            [
                scope,
                *guards,
                *allocation_guards,
                *pool_guards,
                (BINDINGS, native, row, next_row),
                (VERSIONS, key, None, version),
                (ATTRIBUTION, token, None, attribution),
                (SYNTHETIC_PROFILES, native, provider, provider),
            ]
        )
        return ProfileBinding.parse(next_row)

    def _approval(self, row, version, context):
        tag = self.store.get(ATTRIBUTION, version["token"])
        if (
            not tag
            or tag["status"] != "PENDING"
            or tag["generation"] != row["generation"]
            or tag["binding_id"] != row["id"]
            or tag["project_id"] != row["project_id"]
            or tag["product_id"] != row["product_id"]
            or tag["native_key"] != version["native_key"]
            or tag["profile_version"] != version["profile_version"]
            or tag["goal_revision"] != context.goal_revision
            or version["input_digest"] != context.input_digest
            or version["expected"] != version["approved_profile"]
            or version["approval_digest"]
            != _sha(
                [
                    _key(row),
                    context.input_digest,
                    version["approved_profile"],
                    version["changed_fields"],
                    tag["destination"],
                    version["reviewed_by"],
                ]
            )
        ):
            raise LifecycleError("profile_approval_changed")
        return tag

    def apply(self, project_id, binding_id, *, generation, revision, now):
        """Apply to emulator and journal atomically, not yet ACTIVE."""
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        self._require_open(scope)
        version = self._journal(row)
        if row["status"] != "PREPARING" or not version or version["phase"] not in {"PREPARED", "APPLIED"}:
            raise LifecycleError("profile_not_preparing")
        if version["phase"] == "APPLIED":
            return ProfileBinding.parse(row)
        try:
            guards = self._ready(row, native, now)
        except LifecycleError:
            return self._quarantine(row, native, scope, "apply_session_unverified", now)
        context, _, plan_guards = self._current_plan(row, now)
        token = self._approval(row, version, context)
        try:
            provider = self._provider_row(native)
        except LifecycleError:
            return self._quarantine(row, native, scope, "apply_profile_unverified", now)
        if (
            not provider
            or provider["revision"] != version["provider_revision"]
            or provider["current"] != version["baseline"]
        ):
            return self._quarantine(row, native, scope, "profile_changed_before_apply", now)
        change = self.provider.change(provider, SyntheticProfile.parse(version["expected"]))
        updated = {**version, "provider_revision": change[3]["revision"], "phase": "APPLIED"}
        next_row = _new_binding(row, "PREPARING", now)
        self._commit(
            [
                scope,
                *guards,
                *plan_guards,
                (BINDINGS, native, row, next_row),
                (VERSIONS, _key(row), version, updated),
                (ATTRIBUTION, version["token"], token, token),
                change,
            ]
        )
        return ProfileBinding.parse(next_row)

    def confirm(self, project_id, binding_id, *, generation, revision, now):
        """Independent readback of exact approved profile; synthetic ACTIVE."""
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        self._require_open(scope)
        version = self._journal(row)
        if row["status"] != "PREPARING" or not version or version["phase"] != "APPLIED":
            raise LifecycleError("profile_not_applied")
        try:
            guards = self._ready(row, native, now)
            context, _, plan_guards = self._current_plan(row, now)
            token = self._approval(row, version, context)
            provider = self._provider_row(native)
        except LifecycleError:
            return self._quarantine(row, native, scope, "activation_verification_failed", now)
        if (
            not provider
            or provider["revision"] != version["provider_revision"]
            or provider["current"] != version["expected"]
        ):
            return self._quarantine(row, native, scope, "profile_readback_mismatch", now)
        next_row = _new_binding(row, "ACTIVE", now)
        self._commit(
            [
                scope,
                *guards,
                *plan_guards,
                (BINDINGS, native, row, next_row),
                (
                    VERSIONS,
                    _key(row),
                    version,
                    {**version, "phase": "VERIFIED", "verified_at": now.isoformat()},
                ),
                (SYNTHETIC_PROFILES, native, provider, provider),
                (ATTRIBUTION, version["token"], token, {**token, "status": "ACTIVE"}),
            ]
        )
        return ProfileBinding.parse(next_row)

    def record_owned_artifact(self, project_id, binding_id, *, generation, revision, collection, now):
        """Simulate one attributable owned object. No network or real material."""
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        self._require_open(scope)
        version = self._journal(row)
        if row["status"] != "ACTIVE" or not version or version["phase"] != "VERIFIED":
            raise LifecycleError("profile_not_active")
        if collection not in OWNED_COLLECTIONS:
            raise LifecycleError("unowned_artifact")
        try:
            guards = self._ready(row, native, now)
            provider = self._provider_row(native)
        except LifecycleError:
            return self._quarantine(row, native, scope, "active_profile_unverified", now)
        _, _, plan_guards = self._current_plan(row, now)
        if (
            not provider
            or provider["current"] != version["expected"]
            or provider["revision"] != version["provider_revision"]
        ):
            return self._quarantine(row, native, scope, "active_profile_drift", now)
        artifact = uuid4().hex
        desired = {**version["expected"], collection: [*version["expected"][collection], artifact]}
        change = self.provider.change(provider, SyntheticProfile.parse(desired))
        updated = {
            **version,
            "expected": desired,
            "provider_revision": change[3]["revision"],
            "owned": [*version["owned"], {"collection": collection, "id": artifact}],
        }
        next_row = _new_binding(row, "ACTIVE", now)
        self._commit(
            [
                scope,
                *guards,
                *plan_guards,
                (BINDINGS, native, row, next_row),
                (VERSIONS, _key(row), version, updated),
                change,
            ]
        )
        return ProfileBinding.parse(next_row)

    def lookup_attribution(self, token: str) -> dict | None:
        """Internal lookup only, immutable original project for late conversions."""
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            return None
        row = self.store.get(ATTRIBUTION, token)
        if not row or row["status"] not in {"ACTIVE", "RETIRED"}:
            return None
        return {
            k: row[k] for k in ("project_id", "product_id", "generation", "goal_revision", "profile_version")
        }

    def redirect_destination(self, token: str) -> str | None:
        """Synthetic redirect resolution; no public endpoint and no legacy /p reuse."""
        if self.lookup_attribution(token) is None:
            return None
        tag = self.store.get(ATTRIBUTION, token)
        binding = self.store.get(BINDINGS, tag["native_key"])
        if (
            tag["status"] != "ACTIVE"
            or not binding
            or binding["id"] != tag["binding_id"]
            or binding["generation"] != tag["generation"]
            or binding["project_id"] != tag["project_id"]
            or binding["product_id"] != tag["product_id"]
            or binding["status"] not in {"ACTIVE", "PAUSED"}
        ):
            return None
        return synthetic_url(tag["destination"])

    def _cancel_claims(self, row, now):
        changes = []
        for claim in self.store.list_namespace(CLAIMS, match={"project_id": row["project_id"]}):
            if claim["binding_id"] == row["id"] and claim["generation"] == row["generation"]:
                if claim["status"] == "RESERVED" and not claim.get("p7_managed"):
                    # P5 claims never dispatch. This is only cancellation of a
                    # logical reservation, not proof of a real provider outcome.
                    changes.append(
                        (
                            CLAIMS,
                            f"{row['project_id']}:{claim['action_id']}",
                            claim,
                            {
                                **claim,
                                "status": "PROVEN_NO_EFFECT",
                                "closed_at": now.isoformat(),
                                "release_cancelled": True,
                            },
                        )
                    )
        return changes

    def _release_changes(self, row, now):
        native = self._native(row)
        if now < _ts(row["updated_at"]):
            raise LifecycleError("clock_regressed")
        next_row = _new_binding(row, "RELEASING", now) if row["status"] in _ACTIVE_STATES else row
        from app.project_profile_execution import cancel_reserved_changes, pending_operations

        execution_changes = [
            change
            for op in pending_operations(self.store, row)
            if op["status"] == "RESERVED"
            for change in cancel_reserved_changes(self.store, op, now)
        ]
        return [
            (BINDINGS, native, row, next_row),
            *self._cancel_claims(row, now),
            *execution_changes,
            *self._retire(self._journal(row)),
        ], next_row

    @staticmethod
    def _native(row):
        from app.community_targets import AccountIdentity

        return AccountIdentity(**row["identity"]).key

    def _raise_minimum(self, gate, project):
        decision = self.store.get(ALLOCATION_DECISION_NAMESPACE, project)
        if decision:
            gate["min_allocation_revision"] = max(gate["min_allocation_revision"], decision["revision"] + 1)
        return gate

    def begin_release(self, project_id, binding_id, *, generation, revision, now):
        now = _when(now)
        row, _ = self._binding(project_id, binding_id, generation, revision, now)
        if row["status"] == "RELEASING":
            return ProfileBinding.parse(row)
        if row["status"] not in _ACTIVE_STATES:
            raise LifecycleError("quarantine_review_required")
        scope = self._scope(row["project_id"], now)
        changes, next_row = self._release_changes(row, now)
        gate = self._raise_minimum(_gate(scope[2]), row["project_id"])
        self._commit([self._with_gate(scope, gate, now), *changes])
        return ProfileBinding.parse(next_row)

    def pause(self, project_id, *, reason: str, expected_scope_revision: int, now):
        now, project = _when(now), _uid(project_id)
        if reason not in PAUSE_REASONS:
            raise LifecycleError("invalid_pause_reason")
        scope = self._scope(project, now, expected_scope_revision)
        gate = _gate(scope[2])
        if gate["disabled"] or gate["deleted"]:
            raise LifecycleError("project_scope_stopped")
        if reason in gate["reasons"]:
            return self.scope(project)
        if gate["pause"] and now >= _ts(gate["pause"]["release_at"]):
            raise LifecycleError("pause_expired")
        if gate["pause"] is None:
            gate["pause"] = {
                "id": str(uuid4()),
                "started_at": now.isoformat(),
                "release_at": (now + timedelta(days=self.policy.hold_days)).isoformat(),
                "warning_at": [(now + timedelta(days=i)).isoformat() for i in self.policy.warning_days],
                "emitted": [],
                "timezone": "UTC",
            }
        gate["reasons"] = sorted([*gate["reasons"], reason])
        changes = [self._with_gate(scope, gate, now)]
        for row in self.store.list_namespace(BINDINGS, match={"project_id": project}):
            if now < _ts(row["updated_at"]):
                raise LifecycleError("clock_regressed")
            if row["status"] in _ACTIVE_STATES:
                status = "PAUSED" if row["status"] == "ACTIVE" else row["status"]
                changes.append((BINDINGS, self._native(row), row, _new_binding(row, status, now)))
            from app.project_profile_execution import cancel_reserved_changes, pending_operations

            for op in pending_operations(self.store, row):
                if op["status"] == "RESERVED":
                    changes.extend(cancel_reserved_changes(self.store, op, now))
        self._commit(changes)
        return self.scope(project)

    def _review(self, project, scope, review, now):
        if (
            not isinstance(review, ResumeReview)
            or _uid(review.project_id) != project
            or type(review.scope_revision) is not int
            or review.scope_revision != (scope[2] or {}).get("revision", 0)
            or review.rights_verified is not True
            or review.funds_verified is not True
            or not _when(review.checked_at) <= now < _when(review.valid_until)
            or _when(review.valid_until) - _when(review.checked_at) > timedelta(hours=1)
        ):
            raise LifecycleError("resume_review_required")
        return _uid(review.reviewer_id)

    def resume(self, project_id, *, reason: str, expected_scope_revision: int, review: ResumeReview, now):
        now, project = _when(now), _uid(project_id)
        scope = self._scope(project, now, expected_scope_revision)
        gate = _gate(scope[2])
        if gate["disabled"] or gate["deleted"] or reason not in gate["reasons"] or not gate["pause"]:
            raise LifecycleError("pause_not_resumable")
        if now >= _ts(gate["pause"]["release_at"]):
            raise LifecycleError("pause_expired")
        reviewer = self._review(project, scope, review, now)
        gate["reasons"] = [item for item in gate["reasons"] if item != reason]
        changes = []
        if not gate["reasons"]:
            # Never reactivate an unknown/stale profile or stale plan. A
            # synthetic rights/funds review does not authorize actual spending.
            for row in self.store.list_namespace(BINDINGS, match={"project_id": project}):
                if row["status"] not in _ACTIVE_STATES:
                    continue
                native = self._native(row)
                if now < _ts(row["updated_at"]):
                    raise LifecycleError("clock_regressed")
                try:
                    changes.extend(self._ready(row, native, now))
                except LifecycleError:
                    self._quarantine(row, native, scope, "resume_session_unverified", now)
                    raise LifecycleError("resume_session_unverified") from None
                # A resume is not a P7 dispatch. Verify settled history and
                # the current allocation even with an explicit funds review.
                context, strategy, plan_guards = self._current_plan(row, now)
                changes.extend(plan_guards)
                if row["status"] == "PAUSED":
                    try:
                        decision, allocation_guards = self.assignments._approved(context, strategy, now)
                    except AssignmentError:
                        raise LifecycleError("allocation_review_required") from None
                    if decision["revision"] != row["allocation_revision"]:
                        raise LifecycleError("allocation_revision_changed")
                    changes.extend(allocation_guards)
                    version = self._journal(row)
                    try:
                        provider = self._provider_row(native)
                    except LifecycleError:
                        provider = None
                    if (
                        not version
                        or version["phase"] != "VERIFIED"
                        or not provider
                        or provider["revision"] != version["provider_revision"]
                        or provider["current"] != version["expected"]
                    ):
                        # Failure prevents the resume of the scope and locks
                        # the affected account for reviewed cleanup.
                        self._quarantine(row, native, scope, "resume_profile_conflict", now)
                        raise LifecycleError("resume_profile_conflict")
                    changes.extend(
                        [
                            (BINDINGS, native, row, _new_binding(row, "ACTIVE", now)),
                            (SYNTHETIC_PROFILES, native, provider, provider),
                        ]
                    )
                else:
                    changes.append((BINDINGS, native, row, _new_binding(row, row["status"], now)))
            gate["pause"] = None
        gate["last_resume_review"] = {
            "reviewer_id": reviewer,
            "reviewed_at": now.isoformat(),
            "reason": reason,
            "execution_authorized": False,
        }
        self._commit([self._with_gate(scope, gate, now), *changes])
        return self.scope(project)

    def _stop_scope(self, project: str, scope, gate, now: datetime, *, deleted: bool, reason: str):
        gate = self._raise_minimum(gate, project)
        gate.update(
            {
                "disabled": True,
                "deleted": gate["deleted"] or deleted,
                "pause": None,
                "reasons": [],
                "stop_reason": reason,
            }
        )
        changes = [self._with_gate(scope, gate, now)]
        for row in self.store.list_namespace(BINDINGS, match={"project_id": project}):
            release, _ = self._release_changes(row, now)
            changes.extend(release)
        for deficit in self.store.list_namespace(DEFICITS, match={"project_id": project}):
            if deficit["status"] == "OPEN":
                key = f"{project}:{deficit['product_id']}:{deficit['role']}"
                changes.append(
                    (
                        DEFICITS,
                        key,
                        deficit,
                        {**deficit, "status": "CANCELLED", "revision": deficit["revision"] + 1},
                    )
                )
        self._commit(changes)
        return self.scope(project)

    def tick(self, project_id, *, expected_scope_revision: int, now) -> tuple[dict, ...]:
        """Managed clock simulation. Durable notices are not delivered externally."""
        now, project = _when(now), _uid(project_id)
        scope = self._scope(project, now, expected_scope_revision)
        gate = _gate(scope[2])
        pause = gate["pause"]
        if pause is None or gate["disabled"] or gate["deleted"]:
            return ()
        if now >= _ts(pause["release_at"]):
            self._stop_scope(project, scope, gate, now, deleted=False, reason="PAUSE_EXPIRED")
            return ()
        changes = []
        notices = []
        for at in pause["warning_at"]:
            if now >= _ts(at) and at not in pause["emitted"]:
                key = f"{project}:{pause['id']}:{at}"
                notice = {
                    "project_id": project,
                    "pause_id": pause["id"],
                    "scheduled_at": at,
                    "release_at": pause["release_at"],
                    "timezone": "UTC",
                    "reason_codes": gate["reasons"],
                    "created_at": now.isoformat(),
                    "notice": "PROFILE_RELEASE_NO_REASSIGNMENT_GUARANTEE",
                    "delivered": False,
                }
                changes.append((NOTICES, key, None, notice))
                notices.append(notice)
                pause["emitted"].append(at)
        if changes:
            self._commit([self._with_gate(scope, gate, now), *changes])
        return tuple(notices)

    def disable_channel(self, project_id, *, expected_scope_revision: int, now):
        now, project = _when(now), _uid(project_id)
        scope = self._scope(project, now, expected_scope_revision)
        gate = _gate(scope[2])
        if gate["disabled"]:
            return self.scope(project)
        return self._stop_scope(project, scope, gate, now, deleted=False, reason="CHANNEL_DISABLED")

    def delete_project(self, project_id, *, expected_scope_revision: int, now):
        """Synthetic lifecycle tombstone, not the legacy customer deletion API."""
        now, project = _when(now), _uid(project_id)
        scope = self._scope(project, now, expected_scope_revision)
        gate = _gate(scope[2])
        if gate["deleted"]:
            return self.scope(project)
        return self._stop_scope(project, scope, gate, now, deleted=True, reason="PROJECT_DELETED")

    def reopen_channel(self, project_id, *, expected_scope_revision: int, review: ResumeReview, now):
        """Explicit new selection after release; old review/credits not reused."""
        now, project = _when(now), _uid(project_id)
        scope = self._scope(project, now, expected_scope_revision)
        gate = _gate(scope[2])
        if gate["deleted"] or not gate["disabled"] or self.assignments.list_project(project):
            raise LifecycleError("channel_not_reopenable")
        reviewer = self._review(project, scope, review, now)
        gate["disabled"] = False
        gate["last_resume_review"] = {
            "reviewer_id": reviewer,
            "reviewed_at": now.isoformat(),
            "reason": "NEW_SELECTION",
            "execution_authorized": False,
        }
        self._commit([self._with_gate(scope, gate, now)])
        return self.scope(project)

    def _pending(self, row):
        from app.project_profile_execution import pending_operations

        return [
            *pending_operations(self.store, row),
            *[
                claim
                for claim in self.store.list_namespace(CLAIMS, match={"project_id": row["project_id"]})
                if claim["binding_id"] == row["id"]
                and claim["generation"] == row["generation"]
                and claim["status"] in {"RESERVED", "UNKNOWN"}
            ],
        ]

    def reconcile_unknown(
        self, project_id, binding_id, *, generation, revision, action_id, outcome, reviewer_id, now
    ):
        """Only synthetic reconciliation; never asserts a real provider receipt."""
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        if row["status"] != "QUARANTINED" or outcome not in {"PROVEN_NO_EFFECT", "SIMULATED_CONFIRMED"}:
            raise LifecycleError("unknown_reconciliation_required")
        scope = self._scope(row["project_id"], now)
        action = _uid(action_id)
        key = f"{row['project_id']}:{action}"
        claim = self.store.get(CLAIMS, key)
        if (
            not claim
            or claim["status"] != "UNKNOWN"
            or claim.get("p7_managed")
            or claim["binding_id"] != row["id"]
            or claim["generation"] != row["generation"]
            or now < _ts(claim["closed_at"])
        ):
            raise LifecycleError("claim_unavailable")
        next_row = _new_binding(row, "QUARANTINED", now)
        self._commit(
            [
                scope,
                (BINDINGS, native, row, next_row),
                (
                    CLAIMS,
                    key,
                    claim,
                    {
                        **claim,
                        "status": outcome,
                        "reconciled_at": now.isoformat(),
                        "reconciled_by": _uid(reviewer_id),
                    },
                ),
            ]
        )
        return ProfileBinding.parse(next_row)

    def retry_release(self, project_id, binding_id, *, generation, revision, reviewer_id, now):
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        if row["status"] != "QUARANTINED" or self._pending(row):
            raise LifecycleError("quarantine_unresolved")
        reviewer = _uid(reviewer_id)
        guards = self._ready(row, native, now)
        version = self._journal(row)
        provider = self._provider_row(native)
        if not provider:
            raise LifecycleError("synthetic_profile_required")
        # The review may accept a restored exact baseline or the original
        # expected owned inventory. Never authorize deleting an unknown object.
        if provider["current"] == provider["neutral"]:
            phase = "PREPARED"
        elif version and provider["current"] == version["expected"]:
            phase = "APPLIED"
        else:
            raise LifecycleError("quarantine_unresolved")
        if version and provider["neutral"] != version["baseline"]:
            raise LifecycleError("quarantine_unresolved")
        key = _key(row)
        old = self.store.get(QUARANTINE, key)
        report = {
            **(
                old
                or {
                    "binding_id": row["id"],
                    "generation": row["generation"],
                    "project_id": row["project_id"],
                    "reason": "unknown_logical_outcome",
                    "observed_at": row["updated_at"],
                }
            ),
            "revision": (old or {}).get("revision", 0) + 1,
            "reviewed_by": reviewer,
            "reviewed_at": now.isoformat(),
            "execution_authorized": False,
        }
        next_row = _new_binding(row, "RELEASING", now)
        changes = [
            scope,
            *guards,
            (BINDINGS, native, row, next_row),
            (SYNTHETIC_PROFILES, native, provider, provider),
            (QUARANTINE, key, old, report),
            *self._retire(version),
        ]
        if version:
            changes.append(
                (
                    VERSIONS,
                    key,
                    version,
                    {**version, "phase": phase, "provider_revision": provider["revision"]},
                )
            )
        self._commit(changes)
        return ProfileBinding.parse(next_row)

    def closed_history(self, project_id, binding_id, *, generation):
        key = f"{_uid(binding_id)}:{_uid(generation)}"
        row = self.store.get(CLOSED, key)
        if row and row["binding"]["project_id"] == _uid(project_id):
            return deepcopy(row)
        return None

    def cleanup(self, project_id, binding_id, *, generation, revision, now):
        """Restore only a completely accounted-for profile in the emulator."""
        historic = self.closed_history(project_id, binding_id, generation=generation)
        if historic:
            return ProfileBinding.parse(historic["binding"])
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        if row["status"] != "RELEASING":
            raise LifecycleError("profile_not_releasing")
        if self._pending(row):
            return self._quarantine(row, native, scope, "unreconciled_claims", now)
        try:
            guards = self._ready(row, native, now)
            provider = self._provider_row(native)
        except LifecycleError:
            return self._quarantine(row, native, scope, "cleanup_session_unverified", now)
        if provider is None:
            return self._quarantine(row, native, scope, "cleanup_profile_unverified", now)
        key = _key(row)
        version = self._journal(row)
        if version and version["phase"] == "CLEANED":
            return ProfileBinding.parse(row)
        if version:
            expected = version["baseline"] if version["phase"] == "PREPARED" else version["expected"]
            if (
                version["phase"] not in {"PREPARED", "APPLIED", "VERIFIED"}
                or provider["neutral"] != version["baseline"]
                or provider["revision"] != version["provider_revision"]
                or provider["current"] != expected
            ):
                return self._quarantine(row, native, scope, "cleanup_inventory_conflict", now)
        elif provider["current"] != provider["neutral"]:
            return self._quarantine(row, native, scope, "cleanup_inventory_conflict", now)
        baseline = SyntheticProfile.parse(provider["neutral"])
        change = self.provider.change(provider, baseline)
        journal = {
            **(
                version
                or {
                    "binding_id": row["id"],
                    "generation": row["generation"],
                    "project_id": row["project_id"],
                    "product_id": row["product_id"],
                    "native_key": native,
                    "profile_version": 0,
                    "baseline": baseline.payload(),
                    "expected": baseline.payload(),
                    "token": None,
                    "owned": [],
                    "execution_authorized": False,
                }
            ),
            "phase": "CLEANED",
            "provider_revision": change[3]["revision"],
            "cleaned_at": now.isoformat(),
        }
        next_row = _new_binding(row, "RELEASING", now)
        self._commit(
            [
                scope,
                *guards,
                (BINDINGS, native, row, next_row),
                (VERSIONS, key, version, journal),
                change,
                *self._retire(version),
            ]
        )
        return ProfileBinding.parse(next_row)

    def finalize_release(self, project_id, binding_id, *, generation, revision, now):
        historic = self.closed_history(project_id, binding_id, generation=generation)
        if historic:
            return ProfileBinding.parse(historic["binding"])
        now = _when(now)
        row, native = self._binding(project_id, binding_id, generation, revision, now)
        scope = self._scope(row["project_id"], now)
        version = self._journal(row)
        if row["status"] != "RELEASING" or not version or version["phase"] != "CLEANED":
            raise LifecycleError("cleanup_readback_required")
        if self._pending(row):
            return self._quarantine(row, native, scope, "unreconciled_claims", now)
        try:
            guards = self._ready(row, native, now)
            provider = self._provider_row(native)
        except LifecycleError:
            return self._quarantine(row, native, scope, "cleanup_session_unverified", now)
        if (
            not provider
            or provider["revision"] != version["provider_revision"]
            or provider["current"] != version["baseline"]
            or provider["neutral"] != version["baseline"]
        ):
            return self._quarantine(row, native, scope, "cleanup_readback_mismatch", now)
        final = _new_binding(row, "CLOSED", now)
        report = {
            "binding": final,
            "profile_version": version["profile_version"],
            "neutral_digest": _sha(version["baseline"]),
            "verified_at": now.isoformat(),
            "provider_revision": provider["revision"],
            "execution_authorized": False,
        }
        self._commit(
            [
                scope,
                *guards,
                (SYNTHETIC_PROFILES, native, provider, provider),
                (BINDINGS, native, row, None),
                (CLOSED, _key(row), None, report),
                (VERSIONS, _key(row), version, {**version, "phase": "CLOSED"}),
                *self._retire(version),
            ]
        )
        return ProfileBinding.parse(final)


def active_profile_guards(store, binding: dict) -> list[SnapshotChange] | None:
    """P5 logical claim/read-only preview must not count stale synthetic ACTIVE."""
    try:
        key = _key(binding)
        version = store.get(VERSIONS, key)
        native = ProfileLifecycle._native(binding)
        provider = SyntheticProfileProvider(store).read(native)
        if (
            binding["status"] != "ACTIVE"
            or not version
            or version["phase"] != "VERIFIED"
            or version["project_id"] != binding["project_id"]
            or version["product_id"] != binding["product_id"]
            or version["generation"] != binding["generation"]
            or version["binding_id"] != binding["id"]
            or version["native_key"] != native
            or not provider
            or provider["revision"] != version["provider_revision"]
            or provider["current"] != version["expected"]
        ):
            return None
        token = store.get(ATTRIBUTION, version["token"])
        if (
            not token
            or token["status"] != "ACTIVE"
            or token["generation"] != binding["generation"]
            or token["binding_id"] != binding["id"]
            or token["project_id"] != binding["project_id"]
            or token["product_id"] != binding["product_id"]
            or token["native_key"] != native
            or token["profile_version"] != version["profile_version"]
        ):
            return None
        return [
            (VERSIONS, key, version, version),
            (SYNTHETIC_PROFILES, native, provider, provider),
            (ATTRIBUTION, version["token"], token, token),
        ]
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
