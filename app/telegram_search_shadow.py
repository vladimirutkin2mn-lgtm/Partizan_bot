"""One private seven-day search comparison. Only A owns the production decision.

The observer receives already measured inputs. It has no transport, does not
submit work and can only append bounded summaries in its own namespace.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import wraps
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_public_post_links import canonical_public_post
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import (
    SEARXNG_SERVICE,
    _candidate,
    _collection_status,
    _context,
    _for_scope,
    _query,
)
from app.telegram_searxng_demand import VERIFICATION_BATCH
from app.telegram_searxng_limits import project_due, service_due
from app.telegram_searxng_reserve import CAPACITY, SEARXNG_RUN, pending_checks, verification_plan
from app.telegram_shadow_communities import community_evidence
from app.telegram_shadow_ledger import Ledger
from app.telegram_shadow_policy import decide, expand
from app.telegram_shadow_receipts import Receipt, costs_allowed, search_receipts
from app.telegram_target_selection import TelegramTargetSelection

JOURNAL = "telegram_search_shadow_v1"
_DAY = timedelta(days=1)
_WINDOW = 7 * _DAY
_MAX_ROWS = 2 * 7 * 24 * 4  # two stages, at most one pair per 15-minute scheduled refresh
_MODE = {"CHANNEL_COMMENT": "COMMENT", "GROUP_REPLY": "REPLY", "STANDALONE_POST": "STANDALONE_POST"}
_Task = Literal["ANY", "COMMENT", "REPLY", "STANDALONE_POST"]
_Action = Literal["ADAPT", "COLLECT", "VERIFY", "WAIT", "UNKNOWN"]
_Gate = Literal[
    "NA", "ENOUGH_TARGETS", "RESERVE_FULL", "RESERVE_EMPTY", "WAITING", "QUEUED",
    "NO_QUERY", "AWAITING_SCAN", "PENDING_CHECKS",
]
_LOG = logging.getLogger(__name__)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Day(_Strict):
    # A reviewed control scenario, never inferred from unused publication quota.
    tasks: tuple[_Task, ...] = Field(max_length=10)
    slots: int = Field(ge=0, le=10)
    backup: bool = False


class _Window(_Strict):
    product: UUID
    project: UUID
    start: AwareDatetime
    release: str = Field(pattern=r"^[a-f0-9]{40}$")


class _Pilot(_Window):
    days: tuple[_Day, ...] = Field(min_length=7, max_length=7)
    adaptive_minutes: int = Field(ge=1, le=1440)
    verify_minutes: int = Field(ge=1, le=1440)
    collect_minutes: int = Field(ge=1, le=1440)


class _Expansion(_Window):
    objective: Literal["NEW_COMMUNITIES"]
    adaptive_minutes: int = Field(ge=1, le=1440)
    verify_minutes: int = Field(ge=1, le=1440)
    collect_minutes: int = Field(ge=1, le=1440)


class _Observed(_Expansion):
    """A single server-authorized window. Cannot be selected by the environment parser."""


_CONFIG = TypeAdapter(_Expansion | _Pilot)


class _Row(_Strict):
    stage: Literal["WEB", "ADAPTIVE"]
    at: AwareDatetime
    deadline: AwareDatetime
    tasks: int | None = Field(ge=0, le=10)
    covered: int | None = Field(ge=0, le=10)
    a: _Action
    b: _Action
    reason: Literal[
        "NO_TASKS", "SLOT_LIMIT", "COVERED", "TOO_LATE", "PENDING", "VERIFY_BLOCKED",
        "COLLECT_BLOCKED", "GAP", "BACKUP", "INCOMPLETE", "EXPAND", "FLOOD_WAIT",
    ]
    target: _Task | None
    collection: _Gate
    verification: _Gate
    attempted: bool | None = None
    reserved: int | None = Field(default=None, ge=0, le=CAPACITY)
    released: int | None = Field(default=None, ge=0, le=3)
    channels: int | None = Field(default=None, ge=0)
    groups: int | None = Field(default=None, ge=0)
    communities: int | None = Field(default=None, ge=0)
    receipt: Receipt | None = None
    complete: bool | None = None


@dataclass(frozen=True)
class _Binding:
    fingerprint: str
    expansion: bool


@dataclass(frozen=True)
class _Sample:
    pilot: _Pilot | _Expansion
    binding: str
    event: str
    row: _Row
    before: dict | None = None
    measurement: str | None = None


def _optional(func):
    @wraps(func)
    def isolated(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            # Never log model validation details, inputs or operator configuration.
            _LOG.warning("Telegram shadow observation unavailable")
            return None
    return isolated


def _pilot():
    raw = getattr(get_settings(), "telegram_search_shadow_json", None)
    return _CONFIG.validate_json(raw.get_secret_value()) if raw else None


def _current(store, now, *, project=None):
    settings = get_settings()
    if getattr(settings, "app_env", None) != "production" or settings.telegram_search_shadow_json is not None:
        return _pilot()
    from app.telegram_shadow_window import load

    window = load(store, settings, now, project=project)
    return window.pilot if window else None


def _active(pilot, now):
    return (pilot and pilot.start <= now < pilot.start + _WINDOW
            and get_settings().partizan_release_sha == pilot.release)


def _digest(run):
    return hashlib.sha256(json.dumps(run, sort_keys=True).encode()).hexdigest()


def _binding(store, pilot, scope):
    project = str(pilot.project)
    grant = store.get("customer_telegram_automation_authorization", project) or {}
    connection = store.get("customer_telegram_connection", project) or {}
    if any(row.get("project_id", project) != project for row in (grant, connection)):
        raise ValueError("Mismatched binding")
    mandate = store.get("growth_mandate", str(pilot.product)) or {}
    fields = (scope, tuple(sorted(mandate["allowed_actions"])), grant.get("authorized_at"),
              grant.get("max_publishes_per_day"), pilot.model_dump_json())
    if isinstance(pilot, _Expansion):
        # Join permission can be withdrawn without issuing a new authorization.
        owner = store.get("customer_acquisition_projects", project) or {}
        fields += (
            grant.get("allow_community_joins"), grant.get("status"), owner.get("access_recovered_at"),
            (owner.get("channel_publisher_modes") or {}).get("TELEGRAM"), connection.get("status"),
        )
    return hashlib.sha256(repr(fields).encode()).hexdigest()


def _history(store, pilot, binding):
    old = store.get(JOURNAL, str(pilot.project))
    if old is None:
        return None, {}
    if old.get("binding") != binding:
        # Never blend a changed plan, owner, revision or account into a running pilot.
        if timestamp(old["end"]) > pilot.start:
            raise ValueError("Shadow context changed")
        return old, {}
    return old, old["events"]


def _ledger(old, events):
    # A subsequent non-overlapping window must not inherit the previous cohort.
    return Ledger.model_validate_json(json.dumps(old["ledger"])) if events else Ledger()


def _append(store, sample, now, evidence=None):
    pilot = sample.pilot
    if _current(store, now) != pilot or not _active(pilot, now) or now < sample.row.at:
        return
    context = _context(store, str(pilot.product), str(pilot.project), now)
    if not context or _binding(store, pilot, context.scope) != sample.binding:
        return
    key = str(pilot.project)
    old, events = _history(store, pilot, sample.binding)
    if sample.event in events or len(events) >= _MAX_ROWS:
        return
    row = sample.row
    updated = {"binding": sample.binding, "end": (pilot.start + _WINDOW).isoformat()}
    if isinstance(pilot, _Expansion):
        ledger = _ledger(old, events)
        if evidence is not None:
            row = row.model_copy(update=ledger.additions(evidence, context.allowed))
        try:
            ledger.observe_waits(store, pilot.start, now)
        except Exception:
            ledger.waits_incomplete = True
        updated["ledger"] = ledger.model_dump(mode="json")
    updated["events"] = {**events, sample.event: row.model_dump(mode="json", exclude_unset=True)}
    # Losing a race may lose a diagnostic. It must never replay the production action.
    changes = [(JOURNAL, key, old, updated)]
    if isinstance(pilot, _Observed):
        from app.telegram_shadow_window import CONTROL, Window

        if not old or old.get("binding") != sample.binding:
            return
        # Check the control in the same transaction. A concurrent stop wins over a late write.
        control = Window(pilot=pilot, binding=sample.binding).model_dump(mode="json")
        changes.append((CONTROL, key, control, control))
    if not store.replace_snapshots(changes):
        _LOG.warning("Telegram shadow observation conflicted")


def _opportunities(selection, allowed):
    if not selection or selection.partial:
        return None
    by_handle = {}
    for row in selection.targets:
        if row.access != "READY":
            continue
        if row.reason != "ELIGIBLE" and not (
            row.reason in {"PENDING", "GROUP_DRAFT_PENDING", "GROUP_DRAFT_AVAILABLE"}
            and row.comment_review in (None, "RESTORED")
            and row.draft_reason not in {"NO_FRESH_CONTEXT", "UNSUITABLE_CONTEXT", "HANDLED"}
        ):
            continue
        if not row.handle or row.mode not in _MODE:
            return None
        mode = _MODE[row.mode]
        if mode in allowed:
            by_handle.setdefault(row.handle, set()).add(mode)
    return tuple(tuple(sorted(modes)) for modes in by_handle.values())


def _compare(store, pilot, ctx, now, selection, *, stage, a, collection="NA", verification="NA",
             reserve=0, pending=0, collect="QUEUED", verify="QUEUED", earliest=None):
    if isinstance(pilot, _Expansion):
        end = pilot.start + _WINDOW
        flood = research_flood_wait_until(store, now=now, clear_expired=False)
        lead = pilot.adaptive_minutes
        if stage == "WEB":
            lead = pilot.verify_minutes if reserve else pilot.collect_minutes
        action, reason = expand(
            stage=stage, reserve=reserve, pending=pending, batch_size=VERIFICATION_BATCH,
            collect=collect, verify=verify, paused=flood is not None,
            minutes_left=int((end - max(now, earliest or now)).total_seconds() // 60), lead_minutes=lead,
        )
        return _Row(stage=stage, at=now, deadline=end, tasks=None, covered=None, a=a, b=action,
                    reason=reason, target="ANY", collection=collection, verification=verification)
    index = (now - pilot.start).days
    day = pilot.days[index]
    deadline = pilot.start + (index + 1) * _DAY
    grant = store.get("customer_telegram_automation_authorization", ctx.project) or {}
    cap = grant.get("max_publishes_per_day", 1)
    mandate = store.get("growth_mandate", ctx.key)
    allowed = set(mandate["allowed_actions"]) & set(_MODE.values())
    opportunities = _opportunities(selection, allowed)
    fields = dict(stage=stage, at=now, deadline=deadline, tasks=len(day.tasks),
                  a=a, collection=collection, verification=verification)
    if (opportunities is None or not allowed or not set(day.tasks) <= allowed | {"ANY"}
            or type(cap) is not int or not 1 <= cap <= 10):
        return _Row(**fields, covered=None, b="UNKNOWN", reason="INCOMPLETE", target=None)
    lead = pilot.adaptive_minutes
    if stage == "WEB":
        lead = pilot.verify_minutes if reserve else pilot.collect_minutes
    # A later scheduled check or FloodWait is a lower bound, never a promise of availability.
    flood = research_flood_wait_until(store, now=now, clear_expired=False)
    start = max(now, earliest or now, flood or now)
    outcome = decide(
        tasks=day.tasks, opportunities=opportunities, slots=min(day.slots, cap),
        reserve=reserve, pending=pending, collect=collect, verify=verify,
        minutes_left=int((deadline - start).total_seconds() // 60), lead_minutes=lead, backup=day.backup,
    )
    action = outcome.pop("action")
    if stage == "ADAPTIVE" and action == "COLLECT":
        action = "ADAPT"
    return _Row(**fields, b=action, **outcome)


@_optional
def initial_binding(store, mandate, project, now):
    """Pin the reviewed project and sender before any awaits in the first round."""
    pilot = _current(store, now, project=project)
    key = str(mandate.product_id)
    if not _active(pilot, now) or (key, project) != (str(pilot.product), str(pilot.project)):
        return None
    ctx = _context(store, key, project, now)
    current = store.get("growth_mandate", key) or {}
    if (not ctx or str(current.get("id")) != str(mandate.id) or current.get("version") != mandate.version
            or set(current["allowed_actions"]) != set(mandate.allowed_actions)):
        return None
    return _Binding(_binding(store, pilot, ctx.scope), isinstance(pilot, _Expansion))


@_optional
def observe_adaptive(store, key, project, selection, now, binding):
    """Freeze first-round supply before A has a chance to improve it."""
    pilot = _current(store, now, project=project)
    if not _active(pilot, now) or (key, project) != (str(pilot.product), str(pilot.project)):
        return None
    ctx = _context(store, key, project, now)
    if not binding or not ctx or binding.fingerprint != _binding(store, pilot, ctx.scope):
        return None
    row = _compare(store, pilot, ctx, now, selection, stage="ADAPTIVE", a="UNKNOWN")
    return _Sample(pilot, binding.fingerprint, f"ADAPTIVE:{now.isoformat()}", row)


@_optional
def eligible_peers(targets, qualified):
    """Use the full final selection before display truncation, including the exact post."""
    channels, groups = set(), set()
    for item in qualified:
        _, _, row, peer = targets[item.id]
        if row.access != "READY" or row.reason != "ELIGIBLE":
            continue
        if row.mode == "CHANNEL_COMMENT":
            if canonical_public_post(item.metadata.get("action_target_url")):
                channels.add(peer)
            else:
                channels.add(None)
        elif row.mode in {"STANDALONE_POST", "GROUP_REPLY"}:
            groups.add(peer)
    return channels, groups


@_optional
def _receipt(store, scope, record, started, completed):
    return Receipt.model_validate(search_receipts(
        store, **scope, record=record, started=started, completed=completed,
    ))


@_optional
def _communities(store, scope, peers, allowed, start, completed):
    channels, groups = peers or (None, None)
    return community_evidence(
        store, **scope, start=start, completed=completed,
        eligible_channel_peers=channels if "CHANNEL" in allowed else None,
        eligible_group_peers=groups if "GROUP" in allowed else None,
    )


@_optional
def finish_adaptive(store, sample, continued, now, *, record, peers):
    # A round can be local. Only a completed refresh can attest to the final supply.
    row = sample.row.model_copy(update={"a": "ADAPT" if continued else "WAIT"})
    pilot = sample.pilot
    evidence = None
    if isinstance(pilot, _Expansion):
        key, project = str(pilot.product), str(pilot.project)
        ctx = _context(store, key, project, now)
        started = timestamp(record.get("attempted_at"))
        if (not ctx or _binding(store, pilot, ctx.scope) != sample.binding
                or record.get("status") != "REFRESHED" or record.get("manual_search")
                or record.get("product_id") != key or record.get("telegram_preflight_project_id") != project
                or not started or not pilot.start <= started <= row.at <= now
                or timestamp(record.get("last_success_at")) != now
                or store.get(REFRESH_NAMESPACE, key) != record):
            return
        scope = {"product": key, "project": project}
        evidence = _communities(store, scope, peers, ctx.allowed, pilot.start, now)
        row = row.model_copy(update={"receipt": _receipt(store, scope, record, started, now)})
        if store.get(REFRESH_NAMESPACE, key) != record:
            return
        sample = replace(sample, event=f"ADAPTIVE:{started.isoformat()}")
    _append(store, replace(sample, row=row), now, evidence)


@_optional
def observe_web(store, now):
    """Observe the first shared-queue turn per fresh measurement, including A's no-op."""
    pilot = _current(store, now)
    if not _active(pilot, now):
        return None
    key, project = str(pilot.product), str(pilot.project)
    run = store.get(REFRESH_NAMESPACE, key) or {}
    measured = timestamp(run.get("last_success_at"))
    started = timestamp(run.get("attempted_at"))
    if not measured or not started or started < pilot.start or run.get("manual_search"):
        return None
    if run.get("telegram_preflight_project_id") != project or not run.get("telegram_searxng_scope"):
        return None
    measurement = _digest(run)
    event = f"WEB:{measured.isoformat()}"
    binding = _binding(store, pilot, run["telegram_searxng_scope"])
    if event in _history(store, pilot, binding)[1]:
        return None
    ctx = _candidate(store, key, now, explain=True)
    if not ctx or ctx.project != project or ctx.scope != run["telegram_searxng_scope"]:
        return None
    prior = store.get(SEARXNG_RUN, key) or {}
    state = _for_scope(ctx, prior, now)
    size = state.get("reserve_size", 0)
    if (prior.get("project_id", project) != project or type(size) is not int or not 0 <= size <= CAPACITY
            or size != len(state.get("reserve", []))):
        return None
    if ctx.demand.stock and ctx.demand.stock.partial:
        # Incomplete evidence prevents a worker turn, but is itself an observation.
        # Never report a shortage, sufficient supply or a hypothetical request.
        deadline, tasks = pilot.start + _WINDOW, None
        if isinstance(pilot, _Pilot):
            index = (now - pilot.start).days
            deadline = pilot.start + (index + 1) * _DAY
            tasks = len(pilot.days[index].tasks)
        row = _Row(stage="WEB", at=now, deadline=deadline, tasks=tasks, covered=None, a="WAIT",
                   b="UNKNOWN", reason="INCOMPLETE", target=None, collection="NA", verification="NA")
        if _digest(store.get(REFRESH_NAMESPACE, key)) != measurement:
            return None
        return _Sample(pilot, binding, event, row, prior, measurement)
    service = store.get(SEARXNG_SERVICE, "instance") or {}
    due = max(project_due(prior), service_due(service, now))
    collection = _collection_status(ctx, state, now, due)
    if collection == "QUEUED" and not _query(ctx, state):
        collection = "NO_QUERY"
    verification, _ = verification_plan(store, ctx, prior, now)
    a = "VERIFY" if verification == "QUEUED" else "COLLECT" if collection == "QUEUED" else "WAIT"
    # B can disagree with A on demand. Keep the same rotation, queue limits and already claimed work.
    demand = replace(ctx.demand, gaps=ctx.allowed, channels=0, groups=0)
    if isinstance(pilot, _Expansion):
        # The independent verification batch still has a ceiling and pending work.
        demand = replace(demand, daily=VERIFICATION_BATCH)
    proposed = replace(ctx, demand=demand)
    collect = _collection_status(proposed, state, now, due)
    verify, _ = verification_plan(store, proposed, prior, now)
    pending = pending_checks(store, ctx, now, limit=10)
    selection = TelegramTargetSelection.from_saved(
        run["telegram_target_selection"], run["telegram_draftable_target_count"],
    )
    row = _compare(
        store, pilot, ctx, now, selection, stage="WEB", a=a, collection=collection, verification=verification,
        reserve=size, pending=pending, collect=collect, verify=verify,
        earliest=timestamp(run.get("next_attempt_at")),
    )
    if row.b == "COLLECT":
        gaps = ctx.allowed if row.target == "ANY" else ("CHANNEL" if row.target == "COMMENT" else "GROUP",)
        query = _query(replace(ctx, demand=replace(demand, gaps=gaps)), state)
        if not query:
            row = row.model_copy(update={"b": "WAIT", "reason": "COLLECT_BLOCKED"})
    if _digest(store.get(REFRESH_NAMESPACE, key)) != measurement:
        return None
    return _Sample(pilot, binding, event, row, prior, measurement)


@_optional
def finish_web(store, sample, now):
    """Only acknowledge durable receipts that appeared in this turn, never a previous success."""
    key = str(sample.pilot.product)
    state = store.get(SEARXNG_RUN, key) or {}
    before = sample.before or {}
    measured = sample.event.removeprefix("WEB:")
    if _digest(store.get(REFRESH_NAMESPACE, key)) != sample.measurement:
        return
    if state and (state.get("project_id") != str(sample.pilot.project)
                  or _binding(store, sample.pilot, state["scope"]) != sample.binding):
        return
    facts = {}
    last = state.get("last_result") or {}
    if (last != before.get("last_result") and last.get("attempted") is True
            and timestamp(state.get("measured_at")) == timestamp(measured)
            and sample.row.at <= timestamp(state["last_attempt_at"])
            <= timestamp(last["recorded_at"]) <= now):
        facts.update(attempted=True, reserved=last.get("reserved_count"))
    elif state.get("last_attempt_at") == before.get("last_attempt_at"):
        facts["attempted"] = False
    transfer = state.get("last_release") or {}
    if (transfer != before.get("last_release") and transfer.get("status") == "RELEASED"
            and timestamp(state.get("released_for")) == timestamp(measured)
            and timestamp(transfer.get("recorded_at")) == sample.row.at):
        facts["released"] = transfer.get("staged_count")
    row = _Row.model_validate({**sample.row.model_dump(), **facts})
    _append(store, replace(sample, row=row), now)


@_optional
def _can_read_cost(store, pilot):
    return costs_allowed(store, str(pilot.product), str(pilot.project))


def _hide_cost(row):
    if not row.receipt:
        return row
    masked = row.receipt.model_copy(update={
        "window_llm_observed": None, "window_llm_priced": None, "window_llm_estimated_usd": None,
    })
    return row.model_copy(update={"receipt": masked})


def private_observation_report(store, *, now):
    """Only the one reviewed window can be shown in its owner's private workspace."""
    result = report(store, now=now, private_only=True)
    return result if result["status"] != "UNAVAILABLE" else None


def report(store, *, now, private_only=False):
    """Server-side read only. Revalidate the binding and allow-list every output field."""
    try:
        from app.telegram_shadow_window import load

        settings = get_settings()
        window = load(store, settings, now, reading=True) if getattr(
            settings, "app_env", None,
        ) == "production" else None
        if private_only and window is None:
            return {"status": "UNAVAILABLE", "rows": []}
        pilot = window.pilot if window else _pilot()
        if pilot and now >= pilot.start and (window or now >= pilot.start + _WINDOW or _active(pilot, now)):
            ctx = _context(store, str(pilot.product), str(pilot.project), now)
            if ctx:
                binding = _binding(store, pilot, ctx.scope)
                old, events = _history(store, pilot, binding)
                if window and (binding != window.binding or not old or old.get("binding") != binding):
                    return {"status": "UNAVAILABLE", "rows": []}
                end = pilot.start + _WINDOW
                rows = [_Row.model_validate_json(json.dumps(row)) for row in events.values()]
                if len(rows) <= _MAX_ROWS and all(pilot.start <= r.at < end and r.at <= now for r in rows):
                    status = "FINISHED" if now >= end else "OK" if rows else "EMPTY"
                    if window and (window.stopped or settings.partizan_release_sha != pilot.release):
                        status = "STOPPED" if window.stopped else "OTHER_RELEASE"
                    output = {"status": status, "start": pilot.start.isoformat(), "end": end.isoformat(),
                              "release": pilot.release[:8]}
                    if isinstance(pilot, _Expansion):
                        ledger = _ledger(old, events)
                        output.update(objective=pilot.objective,
                                      flood=ledger.wait_totals(pilot.start, min(now, end)))
                        if not _can_read_cost(store, pilot):
                            rows = [_hide_cost(r) for r in rows]
                        current = _context(store, ctx.key, ctx.project, now)
                        if not current or _binding(store, pilot, current.scope) != binding:
                            return {"status": "UNAVAILABLE", "rows": []}
                    hidden = set() if isinstance(pilot, _Expansion) else {
                        "receipt", "channels", "groups", "communities", "complete",
                    }
                    output["rows"] = [
                        r.model_dump(mode="json", exclude=hidden) for r in sorted(rows, key=lambda x: x.at)
                    ]
                    return output
    except Exception:
        _LOG.warning("Telegram shadow report unavailable")
    return {"status": "UNAVAILABLE", "rows": []}
