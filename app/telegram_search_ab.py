"""One version-bound switchback for the scheduled FemDom worker. Never starts a worker."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt

from app.config import get_settings
from app.runtime_store import get_runtime_store
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_search_experiment import Plan, Requests, Window, schedule
from app.telegram_shadow_policy import expand

CONTROL = "telegram_search_switchback_v1"
_DISPATCH = ContextVar("telegram_search_assignment", default=None)
_LOG = logging.getLogger(__name__)


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class Design(_Strict):
    start: AwareDatetime
    minutes: int = Field(ge=360, le=1440)
    pairs: int = Field(ge=1, le=31)
    seed: NonNegativeInt
    caps: Requests
    budget_usd_cents: NonNegativeInt


class _Counts(_Strict):
    starts: NonNegativeInt = 0
    completed: NonNegativeInt = 0
    adaptive: NonNegativeInt = 0
    partial: bool = False
    reserved: dict[str, NonNegativeInt] = Field(default_factory=dict)
    confirmed: dict[str, NonNegativeInt] = Field(default_factory=dict)
    reserved_cents: NonNegativeInt = 0
    skipped_similar: NonNegativeInt = 0


class _Trial(_Strict):
    release: str = Field(pattern=r"^[a-f0-9]{40}$")
    inventory: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan: Plan
    unit_cents: NonNegativeInt = 0
    stopped: bool = False
    counts: dict[str, _Counts] = Field(default_factory=dict)
    pending: dict[str, str] = Field(default_factory=dict)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tag(window: Window) -> str:
    return _digest(window.model_dump(mode="json"))


def _pilot_binding(store, settings, release, design, inventory, now):
    from app import telegram_search_shadow as shadow
    from app import telegram_shadow_window as observation
    from app import workspace_llm_cost_pilot as scope

    product, project = scope._PRODUCT_ID, scope._PROJECT_ID
    if (not observation._production(settings) or not settings.telegram_searxng_enabled
            or settings.partizan_release_sha != release):
        return None
    prior = store.get(observation.CONTROL, project)
    if prior is not None:
        old = observation.Window.model_validate_json(json.dumps(prior))
        if not old.stopped and now < old.pilot.start + shadow._WINDOW:
            return None
    pilot = shadow._Observed(
        project=UUID(project), product=UUID(product), release=release, start=design.start,
        objective="NEW_COMMUNITIES", adaptive_minutes=15, verify_minutes=15, collect_minutes=30,
    )
    binding = observation._verified_binding(store, settings, pilot, now)
    mandate = store.get("growth_mandate", product) or {}
    if not binding or set(mandate.get("allowed_platforms", ())) != {"TELEGRAM"}:
        return None
    return _digest([
        binding, inventory, design.model_dump(mode="json"), settings.telegram_catalog_discovery_enabled,
        settings.telegram_audience_semantic_enabled, settings.telegram_audience_semantic_model,
        settings.workspace_llm_cost_tariffs_json,
    ])


def _inventory(store):
    from app import workspace_llm_cost_pilot as scope
    from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
    from app.telegram_searxng_reserve import SEARXNG_RUN

    product = scope._PRODUCT_ID
    rows = store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": product})
    return _digest([sorted(map(_digest, rows)), store.get(SEARXNG_RUN, product)])


def _unit_cents(settings):
    # Reserve the full configured input tier at its highest rate plus the output ceiling.
    # This is an estimate, never a provider invoice. No release of unused reservations.
    from app.telegram_audience_semantic_fit import MAX_OUTPUT_TOKENS
    from app.workspace_llm_costs import _price_book

    _, prices = _price_book(settings.workspace_llm_cost_tariffs_json)
    rates = prices.get((settings.telegram_audience_semantic_model, "default"))
    if not rates or not rates.max_input_tokens:
        return None
    peak = max(rates.input_per_million, rates.cached_input_per_million,
               rates.cache_write_30m_per_million or 0, rates.cache_write_12h_per_million or 0)
    return max(1, ceil((peak * rates.max_input_tokens + rates.output_per_million * MAX_OUTPUT_TOKENS)
                       / Decimal(10000)))


def prepare(store, settings, release, design, now):
    """An operator previews only the schedule, caps and fingerprint before explicit approval."""
    if (not now <= design.start <= now + timedelta(days=1)
            or design.start.utcoffset() != timedelta()
            or (design.caps.paid and (not settings.telegram_audience_semantic_enabled
                                      or not _unit_cents(settings)
                                      or design.budget_usd_cents < _unit_cents(settings)))):
        return None
    inventory = _inventory(store)
    binding = _pilot_binding(store, settings, release, design, inventory, now)
    if not binding:
        return None
    plan = Plan(**design.model_dump(), objective="NEW_COMMUNITIES", attribution_minutes=0, scope=binding)
    return _Trial(release=release, inventory=inventory, plan=plan,
                  unit_cents=_unit_cents(settings) if design.caps.paid else 0)


def _pack(trial):
    payload = trial.model_dump(mode="json")
    return {**payload, "checksum": _digest(payload)}


def _read(raw):
    payload = dict(raw)
    checksum = payload.pop("checksum", None)
    if checksum != _digest(payload):
        raise ValueError("Damaged switchback control")
    trial = _Trial.model_validate_json(json.dumps(payload))
    if trial.model_fields_set != set(_Trial.model_fields):
        raise ValueError("Incomplete control")
    plan = trial.plan
    Design(**plan.model_dump(include=set(Design.model_fields)))
    keys = {tag(w) for w in schedule(plan)}
    names = set(Requests.model_fields)
    if (not trial.counts.keys() <= keys or not trial.pending.keys() <= names
            or not set(trial.pending.values()) <= trial.counts.keys()
            or bool(plan.caps.paid) != bool(trial.unit_cents)):
        raise ValueError("Invalid control")
    for key, row in trial.counts.items():
        if (row.model_fields_set != set(_Counts.model_fields)
                or not row.adaptive <= row.completed <= row.starts
                or not (row.reserved.keys() | row.confirmed.keys()) <= names
                or row.reserved_cents != trial.unit_cents * row.reserved.get("paid", 0)
                or row.reserved_cents > plan.budget_usd_cents):
            raise ValueError("Invalid counters")
        for source in names:
            known = row.confirmed.get(source, 0) + (row.skipped_similar if source == "similar" else 0)
            used = row.reserved.get(source, 0)
            if used > getattr(plan.caps, source) or used != known + int(trial.pending.get(source) == key):
                raise ValueError("Incomplete source ledger")
    return trial


def manage(store, settings, *, action, release, now, design=None, approved=None):
    from app import telegram_shadow_window as observation
    from app import workspace_llm_cost_pilot as scope

    project = scope._PROJECT_ID
    if (not observation._production(settings) or not re.fullmatch("[a-f0-9]{40}", release or "")
            or settings.partizan_release_sha != release):
        return "blocked"
    raw = store.get(CONTROL, project)
    if action == "stop":
        if raw is None or raw.get("stopped") is True:
            return "inactive"
        try:
            trial = _read(raw)
            trial.stopped = True
            stopped = _pack(trial)
        except (TypeError, ValueError):
            # Preserve the corrupt evidence. An emergency stop must still work.
            stopped = {**raw, "stopped": True}
        return "stopped" if store.compare_and_swap(CONTROL, project, raw, stopped) else "conflict"
    if raw is not None:
        return "existing"
    trial = prepare(store, settings, release, design, now)
    if trial is None:
        return "blocked"
    if action == "preview":
        return trial.plan.model_dump(mode="json")
    if action != "start" or approved != trial.plan.scope:
        return "blocked"
    from app.database_advisory_lock import runtime_advisory_lock
    from app.telegram_search_requests import SEARCH_LOCK

    with runtime_advisory_lock(store, SEARCH_LOCK, scope._PRODUCT_ID) as held:
        if not held or prepare(store, settings, release, design, now) != trial:
            return "conflict"
        return "scheduled" if store.put_if_absent(CONTROL, project, _pack(trial)) else "conflict"


def _active(store, trial, now):
    plan = trial.plan
    if trial.stopped or now < plan.start or plan.objective != "NEW_COMMUNITIES":
        return None
    if plan.caps.paid and trial.unit_cents != _unit_cents(get_settings()):
        return None
    design = Design(**plan.model_dump(include=set(Design.model_fields)))
    selected = next((w for w in schedule(plan) if w.start <= now < w.end), None)
    if selected and _pilot_binding(
        store, get_settings(), trial.release, design, trial.inventory, now,
    ) == plan.scope:
        return selected
    return None


def separate_probe_allowed(store, project: str, now) -> bool:
    """Keep standalone diagnostics out of scheduled and active trials, even on a stale binding."""
    try:
        raw = store.get(CONTROL, project)
        if raw is None:
            return True
        trial = _read(raw)
        return trial.stopped or now >= schedule(trial.plan)[-1].end
    except Exception:
        return False


def current(store, product: str, project: str, now) -> Window | None:
    from app import workspace_llm_cost_pilot as scope

    if (product, project) != (scope._PRODUCT_ID, scope._PROJECT_ID):
        return None
    try:
        raw = store.get(CONTROL, project)
        return _active(store, _read(raw), now) if raw else None
    except Exception:
        _LOG.warning("Search assignment unavailable")
        return None


def _update(store, window, now, edit, changes=()):
    from app import workspace_llm_cost_pilot as scope

    project = scope._PROJECT_ID
    raw = store.get(CONTROL, project)
    trial = _read(raw)
    if _active(store, trial, now) != window:
        return False
    counts = trial.counts.setdefault(tag(window), _Counts())
    if not edit(trial, counts):
        return False
    return store.replace_snapshots([(CONTROL, project, raw, _pack(trial)), *changes])


def reserve_request(store, window, source: str, now, *, changes=()) -> bool:
    """Atomic with the ordinary source claim. An unknown outcome locks that source across arms."""
    def reserve(trial, counts):
        if (source in trial.pending or source not in Requests.model_fields
                or counts.reserved.get(source, 0) >= getattr(window.plan.caps, source)):
            return False
        if source == "paid":
            amount = _unit_cents(get_settings())
            if not amount or counts.reserved_cents + amount > window.plan.budget_usd_cents:
                return False
            counts.reserved_cents += amount
        trial.pending[source] = tag(window)
        counts.reserved[source] = counts.reserved.get(source, 0) + 1
        return True

    return _update(store, window, now, reserve, changes)


def finish_request(store, window, source: str, now, *, requested=True) -> None:
    def finish(trial, counts):
        if trial.pending.get(source) != tag(window):
            return False
        del trial.pending[source]
        if requested:
            counts.confirmed[source] = counts.confirmed.get(source, 0) + 1
        elif source == "similar":
            counts.skipped_similar += 1
        else:
            return False
        return True

    try:
        _update(store, window, now, finish)
    except Exception:
        _LOG.warning("Incomplete switchback receipt")


def begin(store, mandate, project, now, *, scheduled):
    from app import workspace_llm_cost_pilot as scope

    product = str(mandate.product_id)
    if (product, project) != (scope._PRODUCT_ID, scope._PROJECT_ID):
        return None
    # A failed control read cannot turn an assigned pass into unmetered A.
    raw = store.get(CONTROL, project)
    if raw is None or raw.get("stopped") is True:
        return None
    trial = _read(raw)
    window = next((w for w in schedule(trial.plan) if w.start <= now < w.end), None)
    if trial.stopped or not window:
        return None
    row = store.get("growth_mandate", product) or {}
    verified = (_active(store, trial, now) == window and str(row.get("id")) == str(mandate.id)
                and row.get("version") == mandate.version
                and set(row["allowed_actions"]) == set(mandate.allowed_actions))
    eligible = scheduled and verified
    counts = trial.counts.setdefault(tag(window), _Counts())
    if eligible:
        counts.starts += 1
    else:
        counts.partial = True
    if not store.compare_and_swap(CONTROL, project, raw, _pack(trial)):
        raise ValueError("Assignment changed before scheduled search")
    if scheduled and not verified and trial.release == get_settings().partizan_release_sha:
        raise ValueError("Assignment cannot be verified")
    return window if eligible else None


def require_live(store, window, now=None):
    if window is None:
        return
    from app import workspace_llm_cost_pilot as scope

    if current(store, scope._PRODUCT_ID, scope._PROJECT_ID, now or datetime.now(UTC)) != window:
        raise ValueError("Expired search assignment")


@contextmanager
def dispatch(store, window):
    require_live(store, window)
    token = _DISPATCH.set((store, window) if window else None)
    try:
        yield
        require_live(store, window)
    finally:
        _DISPATCH.reset(token)


def assigned(store, product):
    context = _DISPATCH.get()
    if not context:
        return None
    from app import workspace_llm_cost_pilot as scope

    origin, window = context
    if str(product) != scope._PRODUCT_ID or store is not origin:
        raise ValueError("Mismatched search assignment")
    require_live(store, window)
    return window


def check_transport(source=None):
    """A lock or network handshake may have taken us past the assignment deadline."""
    context = _DISPATCH.get()
    if not context:
        return False
    from app import workspace_llm_cost_pilot as scope

    store, window = context
    now = datetime.now(UTC)
    require_live(store, window, now)
    if source and source != "inspect":
        pending = (store.get(CONTROL, scope._PROJECT_ID) or {}).get("pending", {})
        if pending.get(source) != tag(window):
            raise ValueError("Missing switchback reservation")
    if source in ("native", "similar", "inspect") and research_flood_wait_until(
        store, now=now, clear_expired=False,
    ):
        raise ValueError("Shared research session paused")
    return True


def expanding(store, window, now):
    if not window or window.arm != "B":
        return False
    require_live(store, window, now)
    action, _ = expand(
        stage="ADAPTIVE", reserve=0, pending=0, batch_size=3, collect="QUEUED", verify="QUEUED",
        minutes_left=int((window.end - now).total_seconds() // 60), lead_minutes=15,
        paused=research_flood_wait_until(store, now=now, clear_expired=False) is not None,
    )
    return action == "ADAPT"


def surfaces(store, window):
    from app import workspace_llm_cost_pilot as scope
    from app.telegram_searxng import _context

    require_live(store, window)
    return _context(store, scope._PRODUCT_ID, scope._PROJECT_ID, datetime.now(UTC)).allowed


def record(store, window, row, peers, completed, *, partial=False):
    from app import workspace_llm_cost_pilot as scope
    from app.telegram_ab_evidence import record_search

    try:
        saved = record_search(
            store, window, product=scope._PRODUCT_ID, project=scope._PROJECT_ID,
            record=row, peers=peers, allowed=surfaces(store, window), completed=completed,
        )

        def measure(trial, counts):
            counts.completed += 1
            counts.adaptive += int(row["adaptive_discovery_rounds"] > 1)
            counts.partial |= partial or not saved or bool(row["telegram_preflight_check_failed"])
            return True

        _update(store, window, datetime.now(UTC), measure)
    except Exception:
        _LOG.warning("Incomplete switchback measurement")


def report(store, settings, now):
    from app import telegram_shadow_window as observation
    from app import workspace_llm_cost_pilot as scope
    from app.telegram_ab_evidence import consistent_histories, summary
    from app.telegram_shadow_receipts import _window

    project, product = scope._PROJECT_ID, scope._PRODUCT_ID
    if (not observation._production(settings)
            or scope.resolve_pilot_owner(store) != settings.workspace_llm_cost_operator_account_id):
        return {"status": "blocked"}
    raw = store.get(CONTROL, project)
    if not raw:
        return {"status": "inactive"}
    trial = _read(raw)
    windows = schedule(trial.plan)
    rows = []
    for w in windows:
        key = tag(w)
        stats = trial.counts.get(key)
        data = summary(store, w)
        unresolved = [name for name, value in trial.pending.items() if value == key]
        complete = bool(now >= w.end and stats and not stats.partial and not unresolved and data["complete"]
                        and stats.starts == stats.completed == data["searches"] and not trial.stopped)
        costs = {}
        if stats and now >= w.start:
            costs = _window(store, product, project, w.start, min(now, w.end - timedelta(microseconds=1)))
        rows.append({
            **data, "arm": w.arm, "start": w.start.isoformat(), "end": w.end.isoformat(),
            "complete": complete, "starts": stats.starts if stats else None,
            "adaptive_searches": stats.adaptive if stats else None,
            "reserved": stats.reserved if stats else None, "unresolved": unresolved,
            "confirmed_requests": {
                k: stats.confirmed.get(k, 0) if k not in unresolved else None
                for k in Requests.model_fields
            } if stats and stats.starts == stats.completed == data["searches"] else None,
            "reserved_usd_cents": stats.reserved_cents if stats else None,
            "project_window_llm_estimated_usd": costs.get("window_llm_estimated_usd"),
            "project_window_llm_observed": costs.get("window_llm_observed"),
            "project_window_llm_priced": costs.get("window_llm_priced"),
            "actual_billed_usd": None,
        })
    valid = (trial.plan.objective == "NEW_COMMUNITIES" and all(r["complete"] for r in rows)
             and consistent_histories(store, windows))
    totals = {arm: sum(r["communities"] for r in rows if r["arm"] == arm) for arm in "AB"} if valid else None
    differences = []
    if valid:
        for index in range(0, len(rows), 2):
            pair = {row["arm"]: row["communities"] for row in rows[index:index + 2]}
            differences.append(pair["B"] - pair["A"])
    return {
        "release": trial.release, "objective": trial.plan.objective, "windows": rows,
        "pair_deltas": differences if valid else None,
        "status": "stopped" if trial.stopped else "pending" if now < windows[-1].end else
        "observed" if valid else "incomplete",
        "communities": totals, "observed_delta_b_minus_a": totals["B"] - totals["A"] if valid else None,
        "winner": None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("preview", "start", "stop", "report"))
    parser.add_argument("--expected-release")
    parser.add_argument("--approved-scope")
    args = parser.parse_args(argv)
    try:
        store, settings = get_runtime_store(), get_settings()
        if args.action == "report":
            result = report(store, settings, datetime.now(UTC))
        else:
            design = None
            if args.action in ("preview", "start"):
                design = Design.model_validate_json(sys.stdin.read(8192))
            result = manage(store, settings, action=args.action, release=args.expected_release,
                            design=design, approved=args.approved_scope, now=datetime.now(UTC))
    except Exception:
        result = "unconfirmed"
    print(json.dumps(result))
    return 2 if (result.get("status") if isinstance(result, dict) else result) in (
        "blocked", "unconfirmed", "conflict",
    ) else 0


if __name__ == "__main__":
    raise SystemExit(main())
