"""P5 isolated logical assignments and reservations, never execution authorization.

Only internal reviewed inputs can reach this service. No HTTP writes, provider
calls, real receipts, spending or real profile mutations. P6 adds a separate
synthetic lifecycle; these claims still never grant execution authority.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from app.account_pool_store import (
    ACCOUNT_NAMESPACE,
    INTAKE_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
)
from app.community_catalog_planning import CatalogRequest, plan_catalog
from app.community_targets import (
    RESTRICTION_NAMESPACE,
    AccountIdentity,
    CommunityTargets,
    TargetCandidate,
    TargetKey,
)
from app.project_growth_plan_store import VERSION_NAMESPACE
from app.runtime_store import RuntimeStateStore

if TYPE_CHECKING:
    from app.account_pool_telegram import TelegramApplication
    from app.project_profile_strategy import StrategyContext, StrategyRequirement, StrategyVersion

BINDINGS = "profile_bindings_v1"  # key = verified platform + native ID
BINDING_INDEX = "profile_binding_index_v1"
SCOPES = "profile_assignment_scopes_v1"
ASSIGN_RECEIPTS = "profile_assignment_receipts_v1"
DEFICITS = "profile_deficit_requests_v1"
CLAIMS = "profile_logical_claims_v1"
LIFECYCLE_GATE = "p6_lifecycle_gate"
MAX_SESSION_AGE = timedelta(hours=24)
_ROLES = {"SEARCH", "PUBLISH"}
_OUTCOMES = {"SIMULATED_CONFIRMED", "PROVEN_NO_EFFECT", "UNKNOWN"}


class AssignmentError(ValueError):
    """Stable code only; never expose a conflicting project's identity."""


def scope_open(scope: dict | None) -> bool:
    """Absent gate is the original P5 simulation; malformed gates fail closed."""
    if scope is None or LIFECYCLE_GATE not in scope:
        return True
    gate = scope[LIFECYCLE_GATE]
    return (
        isinstance(gate, dict) and gate.get("disabled") is False
        and gate.get("deleted") is False and gate.get("reasons") == []
        and gate.get("pause") is None
        and type(gate.get("min_allocation_revision")) is int
        and gate["min_allocation_revision"] >= 0
    )


def _uid(value) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise AssignmentError("invalid_identifier") from None


def _when(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise AssignmentError("aware_time_required")
    return value.astimezone(UTC)


def _revision(value: int, *, initial: bool = False) -> None:
    if type(value) is not int or not int(not initial) <= value < 2**63:
        raise AssignmentError("invalid_revision")


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _role(role) -> str:
    if not isinstance(role, str) or role not in _ROLES:
        raise AssignmentError("invalid_role")
    return role


def _count(value, *, positive=False):
    if type(value) is not int or value < int(positive):
        raise AssignmentError("plan_capacity_unknown")
    return value


def profile_key_for(strategy_id, strategy_revision: int, requirement: StrategyRequirement, role: str) -> str:
    _revision(strategy_revision)
    return _sha([_uid(strategy_id), strategy_revision, asdict(requirement), _role(role)])


@dataclass(frozen=True, slots=True)
class ProfileBinding:
    id: str
    project_id: str
    product_id: str
    account_id: str
    identity: AccountIdentity
    role: str
    profile_key: str
    plan_revision: int
    strategy_id: str
    strategy_revision: int
    allocation_revision: int
    segment_id: str
    requirement: dict
    revision: int
    generation: str
    status: str
    created_at: str
    updated_at: str
    execution_authorized: bool = False

    @classmethod
    def parse(cls, row: dict) -> ProfileBinding:
        return cls(**{**deepcopy(row), "identity": AccountIdentity(**row["identity"])})


@dataclass(frozen=True, slots=True)
class ReadyPoolAccount:
    account_id: str
    identity: AccountIdentity
    role: str
    status: str
    session_revision: int
    account_revision: int
    binding: ProfileBinding | None = None


@dataclass(frozen=True, slots=True)
class DeficitRequest:
    id: str
    project_id: str
    product_id: str
    role: str
    profile_key: str
    plan_revision: int
    strategy_id: str
    strategy_revision: int
    priority: int
    revision: int
    status: str
    created_at: str
    execution_authorized: bool = False


@dataclass(frozen=True, slots=True)
class LogicalClaim:
    action_id: str
    project_id: str
    binding_id: str
    generation: str
    plan_revision: int
    strategy_id: str
    strategy_revision: int
    allocation_revision: int
    native_key: str
    target_key: str
    community_key: str
    actual_community_key: str
    slot_at: str
    status: str
    created_at: str
    closed_at: str | None = None
    execution_authorized: bool = False


def _claim_view(row: dict) -> LogicalClaim:
    return LogicalClaim(**{key: row[key] for key in LogicalClaim.__dataclass_fields__ if key in row})


class ProfileAssignments:
    def __init__(
        self, store: RuntimeStateStore, applications: dict[str, TelegramApplication], *,
        workspace_read_scope: str | None = None,
    ):
        self._workspace_read_scope = workspace_read_scope
        self.store = store
        self.applications = applications

    def _read_ready(self, account_id, role, now, *, preview_scope=None):
        account_id, role, now = _uid(account_id), _role(role), _when(now)
        account = self.store.get(ACCOUNT_NAMESPACE, account_id)
        if not account:
            return None
        try:
            identity = AccountIdentity(account["native_id"], account["platform"])
            if (
                account["id"] != account_id or account["ownership"] != "PARTIZAN"
                or account["status"] not in {"AUTHORIZED", "NEEDS_SETUP"}
                or (account["status"] == "AUTHORIZED" and not (
                    isinstance(account.get("username"), str)
                    and re.fullmatch(r"[A-Za-z0-9_]{1,64}", account["username"])
                ))
                or (account["status"] == "NEEDS_SETUP" and account.get("username") is not None)
                or type(account["revision"]) is not int or account["revision"] < 0
            ):
                return None
            index = self.store.get(NATIVE_INDEX_NAMESPACE, identity.key)
            if not index or index["account_id"] != account_id:
                return None
            sid = _uid(account["session_ids"][role])
            session = self.store.get(SESSION_NAMESPACE, sid)
            if not session:
                return None
            # Workspace enrollments cannot become general P5 inventory, even if an
            # operator later supplies an application of the same name. Only the
            # matching owner's read-only projection may inspect this candidate.
            if session.get("application_id") == "workspace-client-publish-v1":
                intake = self.store.get(INTAKE_NAMESPACE, _uid(session["intake_id"]))
                if (not preview_scope or not intake or intake.get("workspace_scope") != preview_scope
                        or intake.get("session_id") != sid or intake.get("account_id") != account_id):
                    return None
            ref = _uid(session.get("secret_ref"))
            vault = self.store.get(VAULT_NAMESPACE, ref)
            if (not vault or vault.get("kind") != "SESSION"
                or not isinstance(vault.get("ciphertext"), str) or not vault["ciphertext"]):
                return None
            checked = _when(datetime.fromisoformat(session["last_checked_at"]))
            app = self.applications.get(session["application_id"])
            if (
                session["id"] != sid or session["account_id"] != account_id
                or session["native_id"] != identity.native_account_id or session["role"] != role
                or session["status"] != "ACTIVE" or session.get("secret_ref") is None
                or type(session["revision"]) is not int or session["revision"] < 0
                or not checked <= now < checked + MAX_SESSION_AGE
                or app is None or app.revision != session["application_revision"]
                or role not in app.roles
            ):
                return None
            if any(
                row.get("reason_code") == "ACCOUNT_BANNED"
                and not (row.get("status") == "CLEARED"
                         and _when(datetime.fromisoformat(row["reviewed_at"])) <= now)
                for row in self.store.list_namespace(
                    RESTRICTION_NAMESPACE, match={"account_key": identity.key},
                )
            ):
                return None
            # Reapply the existing legacy-ownership collision rules without
            # decrypting or reading credentials.
            for namespace in ("customer_telegram_connection", "managed_telegram_connection"):
                for related in self.store.list_namespace(namespace):
                    if any(
                        str(related.get(key)) == str(identity.native_account_id)
                        for key in ("telegram_user_id", "native_account_id", "native_id", "user_id")
                    ):
                        return None
                    if (account.get("username") and isinstance(related.get("username"), str)
                        and related["username"].strip().lstrip("@").casefold()
                        == account["username"].casefold()):
                        return None
        except (ValueError, TypeError, AttributeError, KeyError):
            return None
        ready = ReadyPoolAccount(account_id, identity, role, account["status"],
                                 session["revision"], account["revision"])
        return ready, [
            (ACCOUNT_NAMESPACE, account_id, account, account),
            (NATIVE_INDEX_NAMESPACE, identity.key, index, index),
            (SESSION_NAMESPACE, sid, session, session),
            (VAULT_NAMESPACE, ref, vault, vault),
        ]

    def ready_account(self, account_id, role, *, now: datetime) -> ReadyPoolAccount | None:
        evidence = self._read_ready(account_id, role, now, preview_scope=self._workspace_read_scope)
        return evidence[0] if evidence else None

    def available_accounts(self, project_id, role, *, now: datetime) -> tuple[ReadyPoolAccount, ...]:
        project = _uid(project_id)
        if not scope_open(self.store.get(SCOPES, project)):
            return ()
        output = []
        for raw in self.store.list_namespace(ACCOUNT_NAMESPACE):
            ready = self.ready_account(raw["id"], role, now=now)
            if ready is None:
                continue
            binding = self.store.get(BINDINGS, ready.identity.key)
            if binding is not None and (
                binding["project_id"] != project or binding["role"] != role
                or binding["status"] not in {"RESERVED", "ACTIVE"}
            ):
                continue
            if binding is not None and binding["status"] == "ACTIVE":
                from app.project_profile_lifecycle import active_profile_guards
                if active_profile_guards(self.store, binding) is None:
                    continue
            output.append(ReadyPoolAccount(
                ready.account_id, ready.identity, ready.role, ready.status,
                ready.session_revision, ready.account_revision,
                ProfileBinding.parse(binding) if binding is not None else None,
            ))
        return tuple(sorted(output, key=lambda row: (row.binding is None, row.identity.key)))

    def list_project(self, project_id) -> tuple[ProfileBinding, ...]:
        project = _uid(project_id)
        return tuple(ProfileBinding.parse(row) for row in self.store.list_namespace(
            BINDINGS, match={"project_id": project}
        ))

    def _binding(self, project_id, binding_id):
        project, binding_id = _uid(project_id), _uid(binding_id)
        index = self.store.get(BINDING_INDEX, binding_id)
        if index is None or index.get("project_id") != project:
            raise AssignmentError("binding_unavailable")
        row = self.store.get(BINDINGS, index["native_key"])
        if row is None or row["project_id"] != project or row["id"] != binding_id:
            raise AssignmentError("binding_unavailable")
        return row, index["native_key"]

    def _scope(self, project):
        old = self.store.get(SCOPES, project)
        new = {**deepcopy(old or {}), "project_id": project, "revision": (old or {}).get("revision", 0) + 1}
        return SCOPES, project, old, new

    def _strategy(
        self, context, strategy_id, strategy_revision, requirement, now, *, execution_recheck=False,
    ):
        from app.project_profile_strategy import StrategyVersionStore

        try:
            return StrategyVersionStore(self.store).guard_current(
                context, _uid(strategy_id), strategy_revision, requirement, now=now,
                execution_recheck=execution_recheck,
            )
        except ValueError:
            raise AssignmentError("strategy_or_plan_stale") from None

    def _plan_period(self, context, now):
        key = f"{context.project_id}:{context.product_id}:{context.plan_revision}"
        version = self.store.get(VERSION_NAMESPACE, key)
        try:
            if version is None or version["id"] != context.plan_id:
                raise KeyError
            days = _count(version["payload"]["request"]["days"], positive=True)
            start = _when(datetime.fromisoformat(version["created_at"]))
            end = start + timedelta(days=days)
            if not start <= now < end:
                raise AssignmentError("plan_period_expired")
            return start, end
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, AssignmentError):
                raise
            raise AssignmentError("plan_capacity_unknown") from None

    def _approved(self, context, version, now):
        from app.project_profile_allocation import (
            ALLOCATION_DECISION_HISTORY,
            ALLOCATION_DECISION_NAMESPACE,
            reviewed_allocation,
        )

        raw = self.store.get(ALLOCATION_DECISION_NAMESPACE, context.project_id)
        review = reviewed_allocation(self.store, context, version, now=now)
        if raw is None or review is None or self.store.get(
            ALLOCATION_DECISION_NAMESPACE, context.project_id,
        ) != raw:
            raise AssignmentError("allocation_review_required")
        _count(review["selected_profiles"], positive=True)
        _count(review["selected_actions"], positive=True)
        _count(review["daily_limit"], positive=True)
        history_key = f"{context.project_id}:{review['revision']}"
        history = self.store.get(ALLOCATION_DECISION_HISTORY, history_key)
        if history != raw:
            raise AssignmentError("allocation_review_required")
        return review, [
            (ALLOCATION_DECISION_NAMESPACE, context.project_id, raw, raw),
            (ALLOCATION_DECISION_HISTORY, history_key, history, history),
        ]

    def _capacity(self, context, version: StrategyVersion, ready, now):
        from app.project_profile_allocation import CAPACITY_NAMESPACE, capacity_account, capacity_evidence

        raw = self.store.get(CAPACITY_NAMESPACE, context.project_id)
        evidence = capacity_evidence(self.store, context, version, now=now)
        if not raw or evidence is None:
            raise AssignmentError("profile_capacity_unverified")
        slots = capacity_account(evidence, ready, version.spec, now=now)
        if not slots or self.store.get(CAPACITY_NAMESPACE, context.project_id) != raw:
            raise AssignmentError("profile_capacity_unverified")
        return evidence, slots, (CAPACITY_NAMESPACE, context.project_id, raw, raw)

    def assign(
        self, context: StrategyContext, *, strategy_id, strategy_revision: int,
        requirement: StrategyRequirement, account_id, role: str, expected_revision: int,
        request_id, now: datetime,
    ) -> ProfileBinding:
        now, request_id, account_id = _when(now), _uid(request_id), _uid(account_id)
        project, product = _uid(context.project_id), _uid(context.product_id)
        strategy_id, role = _uid(strategy_id), _role(role)
        if role != "PUBLISH":
            raise AssignmentError("strategy_role_unsupported")
        _revision(expected_revision, initial=True)
        profile_key = profile_key_for(strategy_id, strategy_revision, requirement, role)
        intent = _sha([product, context.plan_revision, profile_key, account_id, expected_revision])
        receipt_key = f"{project}:{request_id}"

        def replay():
            receipt = self.store.get(ASSIGN_RECEIPTS, receipt_key)
            if receipt is None:
                return None
            if receipt["intent"] != intent:
                raise AssignmentError("idempotency_conflict")
            historic = receipt["binding"]
            current = self.store.get(BINDINGS, AccountIdentity(**historic["identity"]).key)
            if (not current or current["id"] != historic["id"]
                or current["generation"] != historic["generation"]):
                raise AssignmentError("binding_generation_closed")
            return ProfileBinding.parse(historic)

        prior = replay()
        if prior is not None:
            return prior
        version, guards = self._strategy(context, strategy_id, strategy_revision, requirement, now)
        self._plan_period(context, now)
        decision, decision_guards = self._approved(context, version, now)
        profiles = decision["selected_profiles"]
        if account_id not in decision["eligible_account_ids"]:
            raise AssignmentError("profile_not_selected")
        ready_guards = self._read_ready(account_id, role, now)
        if ready_guards is None:
            raise AssignmentError("account_unavailable")
        ready, pool_guards = ready_guards
        _, _, capacity_guard = self._capacity(context, version, ready, now)
        scope = self._scope(project)
        if not scope_open(scope[2]):
            raise AssignmentError("project_scope_stopped")
        minimum = ((scope[2] or {}).get(LIFECYCLE_GATE) or {}).get("min_allocation_revision", 0)
        if decision["revision"] < minimum:
            raise AssignmentError("new_allocation_required")
        old = self.store.get(BINDINGS, ready.identity.key)
        if old is not None and (
            old["project_id"] != project or old["product_id"] != product or old["account_id"] != account_id
            or old["role"] != role or old["profile_key"] != profile_key or old["status"] != "RESERVED"
        ):
            raise AssignmentError("account_unavailable")
        if (old["revision"] if old else 0) != expected_revision:
            prior = replay()
            if prior is not None:
                return prior
            raise AssignmentError("binding_revision_conflict")
        # Scope CAS also serializes project-profile counts for different native keys.
        if old is None and len(self.list_project(project)) >= profiles:
            raise AssignmentError("profile_limit")
        if old is not None and any(
            claim["binding_id"] == old["id"] and claim["status"] in {"RESERVED", "UNKNOWN"}
            for claim in self.store.list_namespace(CLAIMS, match={"project_id": project})
        ):
            raise AssignmentError("binding_busy")
        stamp = now.isoformat()
        row = {
            "id": old["id"] if old else str(uuid4()), "project_id": project, "product_id": product,
            "account_id": account_id, "identity": asdict(ready.identity), "role": role,
            "profile_key": profile_key,
            "plan_revision": context.plan_revision, "strategy_id": strategy_id,
            "strategy_revision": strategy_revision, "allocation_revision": decision["revision"],
            "segment_id": context.segment_id, "requirement": json.loads(json.dumps(asdict(requirement))),
            "revision": expected_revision + 1, "generation": old["generation"] if old else str(uuid4()),
            "status": "RESERVED", "created_at": old["created_at"] if old else stamp,
            "updated_at": stamp, "execution_authorized": False,
        }
        index = {"project_id": project, "native_key": ready.identity.key}
        changes = [*guards, *pool_guards, capacity_guard, *decision_guards, scope,
                   (BINDINGS, ready.identity.key, old, row),
                   (ASSIGN_RECEIPTS, receipt_key, None, {"intent": intent, "binding": row})]
        if old is None:
            changes.append((BINDING_INDEX, row["id"], None, index))
        deficit_key = f"{project}:{product}:{role}"
        deficit = self.store.get(DEFICITS, deficit_key)
        if (
            deficit and deficit["status"] == "OPEN" and deficit["profile_key"] == profile_key
            and deficit["plan_revision"] == context.plan_revision
        ):
            changes.append((DEFICITS, deficit_key, deficit, {
                **deficit, "status": "FULFILLED", "revision": deficit["revision"] + 1,
            }))
        if not self.store.replace_snapshots(changes):
            prior = replay()
            if prior is not None:
                return prior
            raise AssignmentError("assignment_conflict")
        return ProfileBinding.parse(row)

    def request_deficit(
        self, context: StrategyContext, *, strategy_id, strategy_revision: int,
        requirement: StrategyRequirement, role: str, now: datetime, expected_revision: int = 0,
        priority: int = 0,
    ) -> DeficitRequest:
        project, product = _uid(context.project_id), _uid(context.product_id)
        strategy_id, role, now = _uid(strategy_id), _role(role), _when(now)
        if role != "PUBLISH":
            raise AssignmentError("strategy_role_unsupported")
        _revision(expected_revision, initial=True)
        if type(priority) is not int or not 0 <= priority <= 100:
            raise AssignmentError("invalid_priority")
        profile = profile_key_for(strategy_id, strategy_revision, requirement, role)
        version, guards = self._strategy(context, strategy_id, strategy_revision, requirement, now)
        key = f"{project}:{product}:{role}"
        scope = self._scope(project)
        if not scope_open(scope[2]):
            raise AssignmentError("project_scope_stopped")
        old = self.store.get(DEFICITS, key)
        if (old and old["profile_key"] == profile and old["plan_revision"] == context.plan_revision
            and old["priority"] == priority and old["status"] == "OPEN"):
            return DeficitRequest(**old)
        from app.project_profile_allocation import CAPACITY_NAMESPACE, capacity_evidence

        self._plan_period(context, now)
        raw = self.store.get(CAPACITY_NAMESPACE, project)
        evidence = capacity_evidence(self.store, context, version, now=now)
        if raw is None or evidence is None or self.store.get(CAPACITY_NAMESPACE, project) != raw:
            raise AssignmentError("profile_capacity_unverified")
        capacity_guard = (CAPACITY_NAMESPACE, project, raw, raw)
        if context.budget_usd is None or context.budget_usd <= 0 or version.spec.max_test_spend_usd <= 0:
            raise AssignmentError("deficit_need_unverified")
        # An existing compatible ready profile is not a deficit: leave allocation
        # to the capacity comparison. Unknown requirements may not trigger login.
        for ready in self.available_accounts(project, role, now=now):
            try:
                self._capacity(context, version, ready, now)
            except AssignmentError:
                continue
            if ready.binding is None or ready.binding.profile_key == profile:
                raise AssignmentError("compatible_profile_available")
        if (old["revision"] if old else 0) != expected_revision:
            raise AssignmentError("deficit_revision_conflict")
        row = {
            "id": old["id"] if old else str(uuid4()), "project_id": project, "product_id": product,
            "role": role, "profile_key": profile, "plan_revision": context.plan_revision,
            "strategy_id": strategy_id, "strategy_revision": strategy_revision, "priority": priority,
            "revision": expected_revision + 1, "status": "OPEN",
            "created_at": old["created_at"] if old else now.isoformat(), "execution_authorized": False,
        }
        if not self.store.replace_snapshots([*guards, capacity_guard, scope, (DEFICITS, key, old, row)]):
            latest = self.store.get(DEFICITS, key)
            if (latest and latest["profile_key"] == profile
                and latest["plan_revision"] == context.plan_revision and latest["priority"] == priority):
                return DeficitRequest(**latest)
            raise AssignmentError("deficit_revision_conflict")
        return DeficitRequest(**row)

    def list_deficits(self, project_id) -> tuple[DeficitRequest, ...]:
        rows = self.store.list_namespace(DEFICITS, match={"project_id": _uid(project_id)})
        return tuple(sorted((DeficitRequest(**row) for row in rows),
                            key=lambda item: (-item.priority, item.created_at, item.id)))

    def _candidate_target(self, context, version, ready, candidate, evidence, now):
        # P4 planner performs permitted neutral fact + current fit + exact
        # canonical target/access/ban checks. No evaluation callback.
        if candidate.format not in version.spec.formats:
            raise AssignmentError("format_not_compatible")
        # Retain known restrictions from every reviewed account in this
        # portfolio, including temporarily unavailable ones. Do not recover a
        # restricted target simply by selecting another author.
        portfolio = {ready.identity, *(AccountIdentity(row["native_id"]) for row in evidence["accounts"])}
        snapshot = CommunityTargets(self.store).capture(
            context.project_id, ((author, candidate) for author in portfolio), as_of=now,
        )
        if any("account_restriction" in row.reasons for row in snapshot.evaluations):
            raise AssignmentError("target_unavailable")
        try:
            result = plan_catalog(self.store, CatalogRequest(
                project_id=context.project_id, product_id=context.product_id,
                product_revision=context.product_revision, segment_id=context.segment_id,
                segment_revision=context.segment_revision, method=version.spec.method,
                filters=version.spec.filters, profiles=(ready.identity,), candidates=(candidate,),
            ), now=now)
        except ValueError:
            raise AssignmentError("target_unavailable") from None
        row = result.snapshot.evaluations[0] if result.snapshot.evaluations else None
        if not row or not row.allowed or row.target is None:
            raise AssignmentError("target_unavailable")
        return row.target

    def reserve_action(
        self, project_id, binding_id, *, generation, expected_binding_revision: int,
        action_id, candidate: TargetCandidate, slot_at: datetime, now: datetime,
    ) -> LogicalClaim:
        project, binding_id, action_id, generation = map(
            _uid, (project_id, binding_id, action_id, generation),
        )
        now, slot_at = _when(now), _when(slot_at)
        _revision(expected_binding_revision)
        if not isinstance(candidate, TargetCandidate):
            raise AssignmentError("target_unavailable")
        key = f"{project}:{action_id}"
        intent = _sha([binding_id, generation, expected_binding_revision, candidate.key,
                       candidate.approved_theme, slot_at.isoformat()])

        def replay():
            existing = self.store.get(CLAIMS, key)
            if existing is None:
                return None
            if existing["intent"] != intent:
                raise AssignmentError("idempotency_conflict")
            return _claim_view(existing)

        previous = replay()
        if previous:
            return previous
        row, changes = self._claim_changes(
            project, binding_id, generation=generation, expected_binding_revision=expected_binding_revision,
            action_id=action_id, candidate=candidate, slot_at=slot_at, now=now,
        )
        if not self.store.replace_snapshots(changes):
            prior = replay()
            if prior is not None:
                return prior
            raise AssignmentError("claim_conflict")
        return _claim_view(row)

    def _claim_changes(
        self, project, binding_id, *, generation, expected_binding_revision,
        action_id, candidate, slot_at, now, existing=None, require_active=False,
    ):
        """Read/validate one logical claim, returning CAS guards without writing.

        P7 uses the same exact target/slot/limit checks before reservation and
        again immediately before simulated dispatch. The existing claim is
        excluded from its own quota check, not from any other action's checks.
        """
        from app.community_evidence_revision import evidence_guard
        from app.project_profile_strategy import StrategyRequirement, resolve_strategy_context

        project, binding_id, action_id, generation = map(
            _uid, (project, binding_id, action_id, generation),
        )
        now, slot_at = _when(now), _when(slot_at)
        _revision(expected_binding_revision)
        if not isinstance(candidate, TargetCandidate):
            raise AssignmentError("target_unavailable")
        key = f"{project}:{action_id}"
        intent = _sha([binding_id, generation, expected_binding_revision, candidate.key,
                       candidate.approved_theme, slot_at.isoformat()])
        if existing is not None and (
            existing.get("intent") != intent or existing.get("status") != "RESERVED"
            or existing.get("action_id") != action_id
        ):
            raise AssignmentError("claim_unavailable")
        evidence_revision = evidence_guard(self.store)
        binding, native_key = self._binding(project, binding_id)
        if (
            binding["generation"] != generation or binding["revision"] != expected_binding_revision
            or binding["status"] not in ({"ACTIVE"} if require_active else {"RESERVED", "ACTIVE"})
            or binding["role"] != "PUBLISH"
        ):
            raise AssignmentError("binding_unavailable")
        profile_guards = []
        if binding["status"] == "ACTIVE":
            from app.project_profile_lifecycle import active_profile_guards
            profile_guards = active_profile_guards(self.store, binding)
            if profile_guards is None:
                raise AssignmentError("profile_readback_required")
        try:
            context = resolve_strategy_context(
                self.store, project, binding["segment_id"], now=now,
                expected_plan_revision=binding["plan_revision"], execution_recheck=require_active,
            )
            requirement = StrategyRequirement(**{**binding["requirement"],
                "formats": tuple(binding["requirement"]["formats"])})
        except ValueError:
            raise AssignmentError("strategy_or_plan_stale") from None
        version, guards = self._strategy(
            context, binding["strategy_id"], binding["strategy_revision"], requirement, now,
            execution_recheck=require_active,
        )
        start, end = self._plan_period(context, now)
        decision, decision_guards = self._approved(context, version, now)
        if decision["revision"] != binding["allocation_revision"]:
            raise AssignmentError("allocation_revision_conflict")
        actions, daily = decision["selected_actions"], decision["daily_limit"]
        ready_guards = self._read_ready(binding["account_id"], "PUBLISH", now)
        if not ready_guards:
            raise AssignmentError("account_unavailable")
        ready, pool_guards = ready_guards
        if ready.identity.key != native_key or ready.status != "AUTHORIZED":
            raise AssignmentError("account_unavailable")
        evidence, slots, capacity_guard = self._capacity(context, version, ready, now)
        if (
            slot_at not in slots or not now <= slot_at < end
            or slot_at >= _when(datetime.fromisoformat(decision["verified_until"]))
            or self.ready_account(ready.account_id, ready.role, now=slot_at) != ready
        ):
            raise AssignmentError("slot_unavailable")
        scope = self._scope(project)  # take before reading any project claims
        if not scope_open(scope[2]):
            raise AssignmentError("project_scope_stopped")
        target = self._candidate_target(context, version, ready, candidate, evidence, now)
        if not any(
            item["account_id"] == ready.account_id and item["native_id"] == ready.identity.native_account_id
            and item["at"] == slot_at.isoformat() and item["target_key"] == target.key
            and item["candidate_key"] == candidate.key for item in decision["slots"]
        ):
            raise AssignmentError("slot_not_selected")
        if self._candidate_target(context, version, ready, candidate, evidence, slot_at) != target:
            raise AssignmentError("target_unavailable")
        active = [claim for claim in self.store.list_namespace(CLAIMS, match={"project_id": project})
                  if claim["status"] != "PROVEN_NO_EFFECT"
                  and (existing is None or claim["action_id"] != action_id)]
        for claim in active:
            if claim["target_key"] == target.key or _theme_overlap(claim, target):
                raise AssignmentError("target_claimed")
            if claim["binding_id"] == binding_id and claim["status"] in {"RESERVED", "UNKNOWN"}:
                raise AssignmentError("binding_busy")
            if claim["native_key"] == native_key and claim["slot_at"] == slot_at.isoformat():
                raise AssignmentError("slot_unavailable")
        period = [
            claim for claim in active
            if start <= _when(datetime.fromisoformat(claim["slot_at"])) < end or claim["status"] == "UNKNOWN"
        ]
        if (sum(claim.get("allocation_revision") == decision["revision"] for claim in period) >= actions
            or len(period) >= version.spec.max_placements):
            raise AssignmentError("plan_action_limit")
        if sum(
            claim["native_key"] == native_key
            and datetime.fromisoformat(claim["slot_at"]).date() == slot_at.date()
            for claim in active
        ) >= daily:
            raise AssignmentError("profile_daily_limit")
        community = target.community.key
        surface = candidate.community.key
        for peer in {community, surface}:
            community_limit = evidence["community_limits"].get(peer, 0)
            if sum(peer in {claim["community_key"], claim.get("actual_community_key")}
                   for claim in period) >= community_limit:
                raise AssignmentError("community_limit")
        # Verify positive evidence one more time. This is not an atomic external
        # permission snapshot; a late provider restriction needs P7's gate.
        if self._candidate_target(context, version, ready, candidate, evidence, now) != target:
            raise AssignmentError("target_unavailable")
        row = {
            "action_id": action_id, "project_id": project, "binding_id": binding_id,
            "generation": generation, "plan_revision": binding["plan_revision"],
            "strategy_id": binding["strategy_id"], "strategy_revision": binding["strategy_revision"],
            "allocation_revision": decision["revision"], "native_key": native_key,
            "target_key": target.key, "community_key": community, "actual_community_key": surface,
            "slot_at": slot_at.isoformat(), "status": "RESERVED", "created_at": now.isoformat(),
            "closed_at": None, "execution_authorized": False, "intent": intent,
            "theme_key": target.theme_key,
            "window_start": target.window_start.isoformat() if target.window_start else None,
            "window_end": target.window_end.isoformat() if target.window_end else None,
        }
        if existing is not None:
            if any(existing.get(field) != row[field] for field in (
                "action_id", "project_id", "binding_id", "generation", "plan_revision",
                "strategy_revision", "allocation_revision", "native_key", "target_key",
                "slot_at", "intent",
            )):
                raise AssignmentError("claim_unavailable")
            row = existing
        return row, [
            *guards, *pool_guards, *profile_guards, capacity_guard, *decision_guards, scope,
            evidence_revision, (BINDINGS, native_key, binding, binding),
            (CLAIMS, key, existing, row),
        ]

    def close_action(
        self, project_id, binding_id, *, generation, action_id, outcome: str, now: datetime,
    ) -> LogicalClaim:
        """Only logical closure. An unknown stays locked and quarantined in P5."""
        project, binding_id, generation, action_id = map(
            _uid, (project_id, binding_id, generation, action_id),
        )
        if outcome not in _OUTCOMES:
            raise AssignmentError("invalid_logical_outcome")
        now = _when(now)
        key = f"{project}:{action_id}"
        old = self.store.get(CLAIMS, key)
        if old is None or old["binding_id"] != binding_id or old["generation"] != generation:
            raise AssignmentError("claim_unavailable")
        if old.get("p7_managed"):
            raise AssignmentError("p7_receipt_required")
        if old["status"] == outcome:
            return _claim_view(old)
        if old["status"] != "RESERVED" or now < _when(datetime.fromisoformat(old["created_at"])):
            raise AssignmentError("claim_closed")
        binding, native_key = self._binding(project, binding_id)
        if binding["generation"] != generation or binding["status"] not in {"RESERVED", "ACTIVE", "PAUSED"}:
            raise AssignmentError("binding_unavailable")
        scope = self._scope(project)
        row = {**old, "status": outcome, "closed_at": now.isoformat()}
        next_binding = (
            {**binding, "status": "QUARANTINED", "revision": binding["revision"] + 1,
             "updated_at": now.isoformat()} if outcome == "UNKNOWN" else binding
        )
        if not self.store.replace_snapshots([
            scope, (CLAIMS, key, old, row), (BINDINGS, native_key, binding, next_binding),
        ]):
            latest = self.store.get(CLAIMS, key)
            if latest and latest["status"] == outcome:
                return _claim_view(latest)
            raise AssignmentError("claim_conflict")
        return _claim_view(row)

    def list_claims(self, project_id) -> tuple[LogicalClaim, ...]:
        return tuple(_claim_view(row) for row in self.store.list_namespace(
            CLAIMS, match={"project_id": _uid(project_id)}
        ))


def _theme_overlap(claim: dict, target: TargetKey) -> bool:
    return bool(
        target.theme_key and target.theme_key == claim.get("theme_key")
        and target.community.key == claim["community_key"]
        and _when(datetime.fromisoformat(claim["window_start"])) < target.window_end
        and target.window_start < _when(datetime.fromisoformat(claim["window_end"]))
    )
