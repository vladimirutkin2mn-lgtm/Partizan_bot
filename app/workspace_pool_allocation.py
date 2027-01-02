"""One extra Telegram author for an owner's private drafts, never for sending.

Enrollment is independent. Only an explicit opt-in can run read-only access
checks in the scheduled worker. A GET recomputes from saved facts only.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app import workspace_llm_cost_pilot as pilot
from app.config import Settings, get_settings
from app.distribution_play_service import DISTRIBUTION_PLAY_NAMESPACE, InMemoryDistributionPlayService
from app.profile_allocation_planner import ProfileSlot, match_draft_slots
from app.runtime_store import MemoryRuntimeStateStore, RuntimeStateStore, SnapshotChange
from app.telegram_client_publishing import _MIN_PUBLISH_INTERVAL
from app.telegram_group_draft_history import group_review_decision
from app.telegram_group_draft_scope import find_group_draft_scope
from app.telegram_message_cadence import TELEGRAM_ACCOUNT_MESSAGE_INTERVAL
from app.telegram_target_selection import TelegramTargetSelection
from app.workspace_pool_candidates import (
    CandidateSnapshot,
    SenderCandidate,
    recheck_stale_candidate,
    workspace_candidates,
)
from app.workspace_pool_limits import PoolLimits, limits_still_valid, workspace_limits
from app.workspace_pool_targets import (
    PoolAccess,
    PoolTarget,
    PoolTargets,
    check_pool_sender,
    collect_pool_targets,
    draft_formats,
)
from app.workspace_telegram_pool_grant import GRANTS, granted_application

STATE = "workspace_telegram_draft_allocation_v1"
_LEASE = timedelta(minutes=2)
_UNCERTAIN = {"ACCESS_UNVERIFIED", "PRECHECK_FAILED", "ACCOUNT_CHANGED", "TARGET_CHANGED", "FLOOD_WAIT"}
_logger = logging.getLogger(__name__)


def _now():
    return datetime.now(UTC)


def _merge(*groups) -> tuple[SnapshotChange, ...]:
    changes = {}
    for group in groups:
        for change in group:
            if changes.setdefault(change[:2], change) != change:
                raise ValueError("planning_inputs_changed")
    return tuple(changes.values())


@dataclass(frozen=True)
class DraftAssignment:
    id: str
    owner_id: UUID
    project_id: UUID
    candidate: SenderCandidate
    target: PoolTarget
    valid_until: datetime
    guards: tuple[SnapshotChange, ...] = field(repr=False)


@dataclass(frozen=True)
class _Choice:
    status: str
    reasons: tuple[str, ...]
    one: int | None = None
    two: int | None = None
    extra_targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Snapshot:
    candidates: CandidateSnapshot
    limits: PoolLimits
    posts: PoolTargets
    choice: _Choice
    expires: datetime
    guards: tuple[SnapshotChange, ...] = field(repr=False)

    play_ids: tuple[str, ...] = ()

    @property
    def pair(self):
        return self.candidates.current, next(iter(self.candidates.pool), None)

    def signature(self):
        # Account/session revisions, target observations and remaining limits
        # must still agree on every use. The private binding never grants P7 rights.
        return {
            "senders": _sender_versions(self.candidates),
            "primary_grant_revision": list(self.limits.primary_grant_revision or ()),
            "keys": list(self.choice.extra_targets),
            "one": self.choice.one, "two": self.choice.two, "plays": list(self.play_ids),
            "targets": [t.snapshot_id for t in self.posts.targets if t.key in self.choice.extra_targets],
        }


def _sender_versions(profiles):
    return [[p.account_id, p.identity.native_account_id, p.account_revision, p.session_revision]
            for p in (profiles.current, *profiles.pool[:1]) if p]


def _ceiling(limits):
    return min(x for x in (limits.remaining_limit, limits.budget_limit, limits.fee_ceiling) if x is not None)


def _schedule(roster, posts, limits):
    paths = tuple((t.target, t.candidate, t.linked_discussion_id) for t in posts)
    slots = []
    for index, author in enumerate(roster):
        user = author.identity.native_account_id
        for at in limits.slots.get(user, ()):
            if index:
                # The account's own cadence is already deducted. Preserve the
                # independent cross-author interval within the same project.
                for previous in slots:
                    if previous.account == author.identity:
                        at = max(at, previous.at + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL)
                    elif abs(previous.at - at) < _MIN_PUBLISH_INTERVAL:
                        at = previous.at + _MIN_PUBLISH_INTERVAL
            if at >= limits.valid_until or (author.valid_until and at >= author.valid_until):
                continue
            keys = tuple(t.key for t in posts if t.can_schedule(user, at))
            if keys:
                slots.append(ProfileSlot(author.identity, at, keys))
    return match_draft_slots(tuple(slots), paths, remaining=_ceiling(limits))


def compare(profiles: CandidateSnapshot, posts: PoolTargets, limits: PoolLimits) -> _Choice:
    """Hold the main sender fixed. An unavailable comparison is never zero uplift."""
    if not profiles.current:
        return _Choice("BLOCKED", profiles.reasons or ("NO_CURRENT",))
    if limits.draft_blockers:
        state = "PAUSED" if "project_paused" in limits.draft_blockers else "BLOCKED"
        return _Choice(state, limits.draft_blockers)
    if not {"COMMENT", "STANDALONE_POST", "REPLY"}.intersection(limits.allowed_actions):
        return _Choice("BLOCKED", ("telegram_drafts_disabled",))
    if not profiles.pool:
        return _Choice("NEED_DATA", profiles.reasons or ("NO_CANDIDATE",))
    if not posts.targets:
        return _Choice("NEED_DATA", tuple(posts.reasons) + ("NO_FRESH_TARGETS",))
    main, second = profiles.current, profiles.pool[0]
    one = len(_schedule((main,), posts.targets, limits))
    both = _schedule((main, second), posts.targets, limits)
    two = len(both)
    # Missing access cannot become incremental capacity by undercounting the
    # incumbent. A proven upper bound, however, needs no second network read.
    if one >= _ceiling(limits):
        reason = "PROJECT_LIMIT" if one == limits.remaining_limit else "BUDGET_LIMIT"
        return _Choice("KEEP_ONE", (reason,), one, one)
    if one == len({t.linked_discussion_id for t in posts.targets}):
        return _Choice("KEEP_ONE", ("UNIQUE_TARGETS_EXHAUSTED",), one, one)
    if (any(t.check_ids for t in posts.targets) or _UNCERTAIN.intersection(posts.reasons)):
        return _Choice("NEED_DATA", ("ACCESS_UNVERIFIED",))
    if not two:
        return _Choice("BLOCKED", tuple(posts.reasons) or ("NO_FRESH_TARGETS",), 0, 0)
    if two <= one:
        return _Choice("KEEP_ONE", ("NO_INCREMENT",), one, one)
    extra = tuple(t.target_key for t in both if t.account == second.identity)
    return _Choice("ADD_SECOND", ("EXTRA_COVERAGE",), one, two, extra)


def _active_plays(store, product_id, profiles, posts, *, now=None, allowed=None):
    """A checked conversation is useful only with a real, current draft path."""
    from app.workspace_pool_drafts import matches_play

    if not posts.targets or not profiles.current:
        return posts, {}
    keys = [(ns, str(product_id)) for ns in (
        DISTRIBUTION_PLAY_NAMESPACE, "audience_distribution_map", "product_intake",
    )]
    if any(t.mode != "CHANNEL_COMMENT" for t in posts.targets):
        keys.append(("autonomous_opportunity_refresh", str(product_id)))
    rows = [(ns, key, store.get(ns, key)) for ns, key in keys]
    saved = MemoryRuntimeStateStore()
    for ns, key, row in rows:
        if row:
            saved.put(ns, key, row)
    try:
        plans = InMemoryDistributionPlayService(saved).get(product_id)
        plays = []
        for play in plans.plays:
            if (play.product_id != product_id or play.platform != "TELEGRAM"
                    or (allowed is not None and play.action_type not in allowed)):
                continue
            if (play.status == "READY" and not play.blockers
                    and str(play.selected_identity_id) == profiles.current.account_id):
                required = {"COMMENT": "COMMENT", "REPLY": "DISCUSSION", "STANDALONE_POST": "STANDALONE"}
                if required.get(play.action_type) in (profiles.current.formats or ()):
                    plays.append(play)
            elif play.status == "BLOCKED" and play.action_type in {"REPLY", "STANDALONE_POST"}:
                scope = find_group_draft_scope(store, product_id, play, now=now)
                if (scope and str(scope.identity_id) == profiles.current.account_id
                        and group_review_decision(store, play, scope) == "NEW"):
                    plays.append(play)
    except (ValueError, KeyError):
        plays = []
    matched = {t.key: [str(p.id) for p in plays if matches_play(p, t, store=saved)] for t in posts.targets}
    eligible = tuple(t for t in posts.targets if matched[t.key])
    guards = tuple((ns, key, row, row) for ns, key, row in rows if row)
    reasons = Counter(posts.reasons)
    for target in posts.targets:
        if not matched[target.key]:
            reasons.subtract(target.access_reasons)
    if not eligible:
        reasons["NO_ACTIVE_PLAN"] = len(posts.targets)
    return replace(posts, targets=eligible, guards=posts.guards + guards, reasons=dict(+reasons)), matched


def _access(state, profiles):
    if not state or state.get("senders") != _sender_versions(profiles):
        return ()
    return tuple(PoolAccess.model_validate(row) for row in state.get("checks", ()))


def _capture(store, settings, owner, project, now, state, *, checks=None):
    profiles = workspace_candidates(store, settings, owner, project, now=now)
    senders = tuple(p for p in (profiles.current, *profiles.pool[:1]) if p)
    ids = tuple(p.identity.native_account_id for p in senders)
    limits = workspace_limits(store, project, ids, now=now)
    posts, plays = PoolTargets((), {}, 0, "", ()), {}
    if len(ids) == 2 and not limits.draft_blockers and limits.allowed_actions:
        posts = collect_pool_targets(
            store, project_id=project, publisher_ids=ids, now=now,
            formats=draft_formats(senders),
            evidence=_access(state, profiles) if checks is None else checks,
        )
        posts, plays = _active_plays(
            store, UUID(pilot._PRODUCT_ID), profiles, posts, now=now, allowed=limits.allowed_actions,
        )
    choice = compare(profiles, posts, limits)
    expires = min(limits.valid_until, *(p.valid_until for p in senders if p.valid_until),
                  *(t.valid_until for t in posts.targets), now + timedelta(days=1))
    return _Snapshot(
        profiles, limits, posts, choice, expires,
        _merge(profiles.guards, limits.guards, posts.guards),
        tuple(sorted(p for key in choice.extra_targets for p in plays[key])),
    )


def _state(store, owner, project, application):
    row = store.get(STATE, str(project))
    if (row and row.get("owner") == str(owner) and row.get("project") == str(project)
            and row.get("product") == pilot._PRODUCT_ID and row.get("app") == application.revision
            and row.get("permission") == "automatic_drafts_only"):
        return row
    return None


def set_allocation(store, settings, owner, project, *, enabled: bool):
    """Owner consents to checks and private drafts, never selects the author."""
    key = str(project)
    grant = store.get(GRANTS, key)
    app = granted_application(store, settings, owner, project)
    if not grant or not app:
        raise ValueError("grant_required")
    before = store.get(STATE, key)
    if enabled and _state(store, owner, project, app):
        return
    if not enabled and not before:
        return
    after = {
        "id": str(uuid4()), "owner": str(owner), "project": key, "product": pilot._PRODUCT_ID,
        "app": app.revision, "permission": "automatic_drafts_only", "created_at": _now().isoformat(),
    } if enabled else None
    if not store.replace_snapshots([(GRANTS, key, grant, grant), (STATE, key, before, after)]):
        raise ValueError("concurrent_change")


def _live_binding(snapshot, state, now):
    binding = (state or {}).get("binding")
    if (binding and not state.get("lease") and snapshot.choice.status == "ADD_SECOND"
            and now < datetime.fromisoformat(binding["until"])
            and binding["scope"] == snapshot.signature()):
        return binding
    return None


def last_search(store, project: UUID):
    """Display #698's previous single-sender funnel, never re-use it as access."""
    row = store.get("autonomous_opportunity_refresh", pilot._PRODUCT_ID) or {}
    if row.get("status") != "REFRESHED":
        row = row.get("last_completed_search") or {}
    eligible = row.get("telegram_draftable_target_count")
    if (row.get("telegram_preflight_project_id") != str(project)
            or row.get("product_id") != pilot._PRODUCT_ID or type(eligible) is not int):
        return None
    selection = TelegramTargetSelection.from_saved(row.get("telegram_target_selection"), eligible)
    if not selection:
        return None
    return {"total": selection.total, "eligible": eligible, "checked_at": row.get("last_success_at"),
            "reasons": dict(Counter(t.reason for t in selection.targets if t.reason != "ELIGIBLE")),
            "partial": selection.partial}


def allocation_view(store, settings, owner, project, *, now=None):
    """Re-evaluate the decision locally. No login, preflight, work queue or writes."""
    from app.workspace_pool_drafts import read_pool_history

    now = now or _now()
    app = granted_application(store, settings, owner, project)
    if not app:
        raise ValueError("grant_required")
    state = _state(store, owner, project, app)
    snap = _capture(store, settings, owner, project, now, state)
    choice, limits = snap.choice, snap.limits
    main, candidate = snap.pair
    binding = _live_binding(snap, state, now)
    checking = bool(state and state.get("lease") and datetime.fromisoformat(state["lease"]) > now)
    reasons = list(choice.reasons)
    if limits.budget_limit is None and choice.one is not None:
        reasons.append("DRAFT_CAPACITY_ONLY")
    if binding:
        reasons.append("DRAFT_PENDING")
    # The empty placeholder from _capture is not an observation. A real capture
    # always has a fingerprint, even when no registry rows were returned.
    captured = bool(snap.posts.fingerprint)
    target_observation = {
        "registry_rows": snap.posts.observed,
        "reasons": snap.posts.reasons,
    } if captured else None
    return {
        "enabled": state is not None, "draft_only": True,
        "status": "CHECKING" if checking else "ASSIGNED" if binding else choice.status,
        "current": main.username if main else None, "candidate": candidate.username if candidate else None,
        "one": choice.one, "two": choice.two,
        "extra": None if choice.two is None else choice.two - choice.one,
        "unique_targets": len({t.linked_discussion_id for t in snap.posts.targets}) if captured else None,
        "target_observation": target_observation,
        "project_remaining": (
            None if limits.project_limit is None or not limits.capacity_known else limits.remaining_limit
        ),
        "budget_limit": limits.budget_limit, "reasons": reasons,
        "checked_at": now.isoformat(), "valid_until": (
            min(datetime.fromisoformat(binding["until"]), snap.expires).isoformat()
            if binding else snap.expires.isoformat() if choice.one is not None else None
        ),
        "assigned_targets": len(choice.extra_targets) if binding else 0,
        "drafts": [], "history": read_pool_history(
            store, owner_id=owner, project_id=project, product_id=UUID(pilot._PRODUCT_ID),
        ),
        "last_search": last_search(store, project),
        "last_assignment": (state or {}).get("last_assignment"),
    }


def _can_check(store, settings, owner, project, leased, limits):
    if store.get(STATE, str(project)) != leased:
        return False
    app = granted_application(store, settings, owner, project)
    if not app or app.revision != leased["app"] or _now() >= datetime.fromisoformat(leased["lease"]):
        return False
    return limits_still_valid(store, project, limits, now=_now())


async def reconcile(store: RuntimeStateStore, settings: Settings):
    """Serialize the pilot's read-only probes. Expiring a lease never restores revoked access."""
    key = pilot._PROJECT_ID
    if not store.get(STATE, key):
        return
    project, owner = UUID(key), pilot.resolve_pilot_owner(store)
    if not owner or not (app := granted_application(store, settings, owner, project)):
        return
    state = _state(store, owner, project, app)
    now = _now()
    if not state or (state.get("lease") and datetime.fromisoformat(state["lease"]) > now):
        return
    leased = {**state, "lease": (now + _LEASE).isoformat(), "operation": str(uuid4())}
    if not store.compare_and_swap(STATE, key, state, leased):
        return

    def authorized():
        return _can_check(store, settings, owner, project, leased, snap.limits)

    snap = _capture(store, settings, owner, project, now, state)
    if ("POOL_SESSION_RECHECK_REQUIRED" in snap.candidates.reasons
            and not snap.candidates.pool and not snap.limits.draft_blockers and authorized()):
        await recheck_stale_candidate(
            store, settings, owner, project, now=now, still_allowed=authorized,
        )
        snap = _capture(store, settings, owner, project, _now(), state)
    senders = _sender_versions(snap.candidates)
    grant_revision = snap.limits.primary_grant_revision
    checks = [r for r in _access(state, snap.candidates) if r.valid_until > _now()]
    # Always establish the incumbent's baseline first. Do not open a second
    # session when quota, budget or the one remaining post makes uplift impossible.
    for sender in snap.pair:
        if (not sender or snap.choice.status != "NEED_DATA"
                or not any(sender.identity.native_account_id in t.check_ids for t in snap.posts.targets)):
            continue
        if not authorized():
            return
        checked = await check_pool_sender(
            store, settings, owner, project, sender, snap.posts, now=_now(), still_allowed=authorized,
        )
        checks.extend(checked)
        snap = _capture(store, settings, owner, project, _now(), state, checks=checks)
        if (senders != _sender_versions(snap.candidates)
                or snap.limits.primary_grant_revision != grant_revision):
            return
    now = _now()
    if now >= datetime.fromisoformat(leased["lease"]):
        return
    # No open transaction across network operations. Re-read the live plan,
    # quota, wallet, project and both identities before attempting a single CAS.
    final = _capture(store, settings, owner, project, now, state, checks=checks)
    if (final.signature() != snap.signature() or final.choice != snap.choice
            or final.posts.fingerprint != snap.posts.fingerprint):
        return
    new = {
        **state, "senders": senders, "lease": None, "binding": None,
        "checks": [r.model_dump(mode="json") for r in checks if r.valid_until > now][-30:],
        "last_decision": final.choice.status, "evaluated_at": now.isoformat(),
        "reasons": list(final.choice.reasons),
    }
    if final.choice.status == "ADD_SECOND" and final.expires > now:
        previous = _live_binding(final, state, now)
        if not previous:
            previous = {
                "id": str(uuid4()), "scope": final.signature(), "until": final.expires.isoformat(),
                "play_ids": list(final.play_ids),
            }
            new["last_assignment"] = {
                "checked_at": now.isoformat(), "candidate": final.pair[1].username,
                "one": final.choice.one, "two": final.choice.two,
                "extra": final.choice.two - final.choice.one,
                "assigned_targets": len(final.choice.extra_targets),
            }
        new["binding"] = previous
    store.replace_snapshots([*final.guards, (STATE, key, leased, new)])


async def run_scheduled_allocation(store):
    """Only the recurring worker calls this. An optional pilot cannot break other projects."""
    try:
        async with asyncio.timeout(65):
            await reconcile(store, get_settings())
    except Exception:
        # No raw customer data, RPC messages, secrets or provider references.
        _logger.warning("Telegram draft allocation unavailable for this sweep")


def draft_assignment(store, *, product_id: UUID, play, now: datetime) -> DraftAssignment | None:
    """Re-authorize one exact work item inside the usual scheduled draft turn."""
    from app.workspace_pool_drafts import matches_play

    key = pilot._PROJECT_ID
    if str(product_id) != pilot._PRODUCT_ID or not store.get(STATE, key):
        return None
    settings, project, owner = get_settings(), UUID(key), pilot.resolve_pilot_owner(store)
    if not owner or not (app := granted_application(store, settings, owner, project)):
        return None
    state = _state(store, owner, project, app)
    if not state or not state.get("binding") or state.get("lease"):
        return None
    snap = _capture(store, settings, owner, project, now, state)
    binding = _live_binding(snap, state, now)
    if (not binding or str(play.id) not in snap.play_ids
            or (play.status == "READY" and str(play.selected_identity_id) != snap.pair[0].account_id)
            or play not in InMemoryDistributionPlayService(store).get(product_id).plays):
        return None
    for target in snap.posts.targets:
        if target.key in snap.choice.extra_targets and matches_play(play, target, store=store):
            return DraftAssignment(
                binding["id"], owner, project, snap.pair[1], target, datetime.fromisoformat(binding["until"]),
                _merge(snap.guards, [(STATE, key, state, state)]),
            )
    return None


def priority_ids(store, product_id) -> frozenset[str]:
    """Hints for ordering existing plays only. draft_assignment verifies all inputs again."""
    if str(product_id) != pilot._PRODUCT_ID:
        return frozenset()
    row = store.get(STATE, pilot._PROJECT_ID)
    if not row or row.get("lease") or not row.get("binding"):
        return frozenset()
    binding = row["binding"]
    if _now() >= datetime.fromisoformat(binding["until"]):
        return frozenset()
    return frozenset(binding["play_ids"])


async def verify_group_assignment(store, product_id, play, assignment: DraftAssignment) -> bool:
    """A busy group may have moved on between the planning and preparation turns."""
    project, owner = assignment.project_id, assignment.owner_id
    settings, target = get_settings(), assignment.target
    profiles = workspace_candidates(store, settings, owner, project, now=_now())
    if not profiles.current or not profiles.pool or profiles.pool[0] != assignment.candidate:
        return False

    def authorized():
        return _now() < assignment.valid_until and all(
            store.get(ns, key) == expected for ns, key, expected, _ in assignment.guards
        )

    for sender in (profiles.current, assignment.candidate):
        uid = sender.identity.native_account_id
        probe = replace(target, check_ids=(uid,))
        checks = await check_pool_sender(
            store, settings, owner, project, sender, PoolTargets((probe,), {}, 1, "", ()),
            now=_now(), still_allowed=authorized,
        )
        if not (
            len(checks) == 1 and checks[0].publisher_id == uid and checks[0].key == target.key
            and checks[0].snapshot_id == target.snapshot_id and checks[0].status == "READY"
            and checks[0].valid_until > _now()
        ):
            return False
    refreshed = draft_assignment(store, product_id=product_id, play=play, now=_now())
    return bool(refreshed and refreshed.id == assignment.id and refreshed.target == target)
