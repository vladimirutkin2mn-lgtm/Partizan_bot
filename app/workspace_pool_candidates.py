"""Owner-scoped evidence for draft planning. No publication or assignment authority."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from app.account_pool_login import PoolLoginError, PoolLoginService
from app.account_pool_store import (
    INTAKE_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    PoolError,
    PoolStore,
)
from app.account_pool_telegram import TelegramLoginError, TelegramLoginProvider
from app.community_evidence_revision import evidence_guard
from app.community_targets import RESTRICTION_NAMESPACE, AccountIdentity
from app.config import Settings
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.project_profile_assignments import (
    BINDINGS,
    MAX_SESSION_AGE,
    SCOPES,
    ProfileAssignments,
    scope_open,
)
from app.provider_secret_store import PROVIDER_SECRET_NAMESPACE, TELEGRAM_SESSION_SECRET_PREFIX
from app.runtime_store import RuntimeStateStore, SnapshotChange
from app.telegram_group_draft_scope import group_sender_binding
from app.workspace_telegram_pool import WorkspaceTelegramPool
from app.workspace_telegram_pool_grant import granted_application

_UNAVAILABLE = "POOL_ACCOUNT_UNAVAILABLE"
_RECHECK = "POOL_SESSION_RECHECK_REQUIRED"
_BAD_DATA = (ValueError, AttributeError, KeyError, TypeError, OverflowError, PoolError, PoolLoginError,
             TelegramLoginError)


@dataclass(frozen=True, slots=True)
class SenderCandidate:
    account_id: str
    identity: AccountIdentity
    username: str | None
    account_revision: int
    session_revision: int
    valid_until: datetime | None
    # Only the existing sender has a campaign slot. Never inherit its format rights.
    formats: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class CandidateSnapshot:
    """Internal only. Guards contain private storage rows, never return them via HTTP."""

    current: SenderCandidate | None
    pool: tuple[SenderCandidate, ...]
    reasons: tuple[str, ...]
    guards: tuple[SnapshotChange, ...] = field(default=(), repr=False, compare=False)
    _pending: tuple[str, int] | None = field(default=None, repr=False, compare=False)


class _Inputs:
    """Keep the exact point reads used by the grant and existing account validators."""

    def __init__(self, store):
        self.store = store
        self.rows = {}
        self.evidence = evidence_guard(store)
        self.slots = []

    def get(self, namespace, entity_key):
        key = namespace, entity_key
        if key not in self.rows:
            self.rows[key] = self.store.get(*key)
        return self.rows[key]

    def list_namespace(self, namespace, *, match=None):
        rows = self.store.list_namespace(namespace, match=match)
        if namespace == "campaign_slot":
            self.slots = rows
        return rows

    def guards(self):
        checked = (
            (ns, key, row, row) for (ns, key), row in self.rows.items()
            if row is not None and ns != BINDINGS
        )
        return (self.evidence, *checked)


def _blocked(store, identity, now):
    if store.get(BINDINGS, identity.key) is not None:
        return "POOL_ACCOUNT_RESERVED"
    for row in store.list_namespace(RESTRICTION_NAMESPACE, match={"account_key": identity.key}):
        if row.get("reason_code") == "ACCOUNT_BANNED" and (
            row.get("status") != "CLEARED" or datetime.fromisoformat(row["reviewed_at"]) > now
        ):
            return "POOL_ACCOUNT_RESTRICTED"
    return None


def _current(store, project, product, now):
    connection = store.get("customer_telegram_connection", project) or {}
    if connection.get("project_id") != project or connection.get("status") != "ACTIVE":
        return None
    identity = AccountIdentity(connection["telegram_user_id"])
    if _blocked(store, identity, now) or any(
        row.get("status") == "ACTIVE" and row.get("project_id") != project
        for row in store.list_namespace("customer_telegram_connection", match={
            "telegram_user_id": identity.native_account_id,
        })
    ):
        return None
    reference = connection["secret_reference"]
    if not reference.startswith(TELEGRAM_SESSION_SECRET_PREFIX):
        return None
    secret = store.get(PROVIDER_SECRET_NAMESPACE, reference) or {}
    if secret.get("reference") != reference or not secret.get("ciphertext"):
        return None
    binding = group_sender_binding(store, product, project, identity.native_account_id, now)
    if isinstance(binding, str):
        return None
    slot = store.get("campaign_slot", str(binding.slot_id))
    if not slot or slot not in store.slots or slot["id"] != str(binding.slot_id):
        return None
    sender = store.get("distribution_identity", str(binding.identity_id))
    eligibility = sender["eligibility"]
    kinds = {kind.upper() for kind in eligibility.get("allowed_opportunity_kinds", [])}
    actions = {action.upper() for action in eligibility.get("allowed_actions", [])}
    formats = frozenset(
        name for name, kind, action in (
            ("COMMENT", "CHANNEL", "COMMENT"), ("DISCUSSION", "GROUP", "REPLY"),
            ("STANDALONE", "GROUP", "STANDALONE_POST"),
        ) if (not kinds or kind in kinds) and (not actions or action in actions)
    )
    if sender["profile_config"].get("rollout_scope") == "CHANNEL_COMMENT_ONLY":
        formats &= {"COMMENT"}
    if not formats:
        return None
    # The customer connection records the time of sign-in, not P3 liveness probes.
    # Its own slot and fresh per-target access constrain this draft-only projection.
    until = datetime.fromisoformat(slot["ends_at"]) if slot.get("ends_at") else None
    if until and until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    # Legacy connections have no numeric revision. A reconnect, including to
    # the same native account, must invalidate the previous access evidence.
    username = connection.get("username")
    if username is not None and not re.fullmatch(r"@?[A-Za-z0-9_]{1,64}", username):
        return None
    revision = [reference, connection.get("connected_at"), connection.get("last_verified_at"), username]
    digest = sha256(repr(revision).encode()).digest()
    return SenderCandidate(
        str(binding.identity_id), identity, username, 0, int.from_bytes(digest[:8]) >> 1, until, formats,
    )


def _check_due(store, identity, session, now):
    # A FloodWait observed during a target check also applies to identity checks.
    from app.workspace_pool_targets import SENDER_WAIT

    row = store.get(SENDER_WAIT, identity.key)
    if row is not None and datetime.fromisoformat(row["until"]) > now:
        return False
    return not session.get("retry_after") or datetime.fromisoformat(session["retry_after"]) <= now


def workspace_candidates(
    store: RuntimeStateStore, settings: Settings, owner: UUID, project: UUID, *, now: datetime,
) -> CandidateSnapshot:
    """Read only. The enrollment grant scopes visibility, never active participation."""
    if now.utcoffset() is None:
        raise ValueError("aware_time_required")
    inputs = _Inputs(store)
    try:
        application = granted_application(inputs, settings, owner, project)
    except _BAD_DATA:
        application = None
    if application is None:
        return CandidateSnapshot(None, (), ("POOL_ACCESS_REQUIRED",))
    try:
        if not scope_open(inputs.get(SCOPES, str(project))):
            return CandidateSnapshot(None, (), ("PROJECT_STOPPED",))
        product = inputs.get(CUSTOMER_PROJECT_NAMESPACE, str(project))["product_id"]
        projects = inputs.list_namespace(CUSTOMER_PROJECT_NAMESPACE, match={"product_id": product})
        if [p["id"] for p in projects if not p.get("deleted_at")] != [str(project)]:
            return CandidateSnapshot(None, (), ("POOL_ACCESS_REQUIRED",))
        current = _current(inputs, str(project), product, now)
    except _BAD_DATA:
        current = None
    if current is None:
        return CandidateSnapshot(None, (), ("CURRENT_SENDER_UNAVAILABLE",))

    # Scope both intake ownership and application resolution to this one grant.
    # P5 still enforces native identity, role, vault, session, revision and legacy collisions.
    service = ProfileAssignments(
        inputs, {application.name: application}, workspace_read_scope=f"{owner}:{project}",
    )
    pool, reasons, pending = {}, [], None
    try:
        workspace = WorkspaceTelegramPool(
            inputs, settings, owner, project, application, TelegramLoginProvider(),
        )
        for view in workspace.list_accounts():
            if view["status"] != "AUTHORIZED":
                reasons.append(_UNAVAILABLE)
                continue
            intake = inputs.get(INTAKE_NAMESPACE, view["id"])
            session = inputs.get(SESSION_NAMESPACE, intake["session_id"])
            identity = AccountIdentity(session["native_id"])
            index = inputs.get(NATIVE_INDEX_NAMESPACE, identity.key)
            reason = _blocked(inputs, identity, now)
            if reason:
                reasons.append(reason)
                continue
            if (identity == current.identity or not index or index["account_id"] != intake["account_id"]
                    or session["status"] not in {"ACTIVE", "CHECK_REQUIRED", "CHECKING"}):
                reasons.append(_UNAVAILABLE)
                continue
            if view["account_status"] == "NEEDS_SETUP":
                reasons.append("POOL_PROFILE_REQUIRED")
                continue
            if view["account_status"] != "AUTHORIZED":
                reasons.append(_UNAVAILABLE)
                continue
            checked = datetime.fromisoformat(session["last_checked_at"])
            if checked > now:
                reasons.append(_UNAVAILABLE)
                continue
            until = checked + MAX_SESSION_AGE
            if until <= now or session["status"] != "ACTIVE":
                reasons.append(_RECHECK)
                if not pending and _check_due(inputs, identity, session, now):
                    pending = session["id"], session["revision"]
                continue
            ready = service.ready_account(intake["account_id"], "PUBLISH", now=now)
            if not ready or ready.status != "AUTHORIZED" or ready.identity != identity:
                reasons.append(_UNAVAILABLE)
                continue
            pool[identity.key] = SenderCandidate(
                ready.account_id, identity, view["username"], ready.account_revision,
                ready.session_revision, until,
            )
    except _BAD_DATA:
        return CandidateSnapshot(current, (), (_UNAVAILABLE,))
    if not pool and not reasons:
        reasons.append("POOL_ACCOUNT_MISSING")
    return CandidateSnapshot(
        current, tuple(pool[k] for k in sorted(pool)), tuple(dict.fromkeys(reasons)),
        inputs.guards(), pending,
    )


async def recheck_stale_candidate(
    store: RuntimeStateStore, settings: Settings, owner: UUID, project: UUID, *,
    still_allowed: Callable[[], bool], now: datetime, provider: TelegramLoginProvider | None = None,
) -> bool:
    """Run only from an opted-in recalculation. One P3 identity check, never sign-in or a message."""
    if still_allowed() is not True:
        return False
    snapshot = workspace_candidates(store, settings, owner, project, now=now)
    if not snapshot._pending:
        return False
    try:
        application = granted_application(store, settings, owner, project)
        if application is None or still_allowed() is not True:
            return False

        class CheckedProvider:
            async def recheck(self, app, session, *, expected_native_account_id):
                # P3 has atomically reserved the expected session and incremented its
                # revision. Revalidate current consent and ownership at the RPC boundary.
                sid, revision = snapshot._pending
                latest = workspace_candidates(store, settings, owner, project, now=now)
                if latest._pending != (sid, revision + 1) or still_allowed() is not True:
                    raise TelegramLoginError("PROVIDER_UNAVAILABLE")
                return await (provider or TelegramLoginProvider()).recheck(
                    app, session, expected_native_account_id=expected_native_account_id,
                )

        login = PoolLoginService(
            PoolStore(store, settings), CheckedProvider(), {application.name: application},
        )
        checked = await login.recheck(*snapshot._pending)
        return checked["status"] == "ACTIVE" and still_allowed() is True
    except _BAD_DATA:
        return False
