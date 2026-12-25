"""The recurring worker owns one shared, demand-driven SearXNG queue."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.customer_telegram_communities import SNAPSHOT_DISPLAY_WINDOW
from app.database_advisory_lock import runtime_advisory_lock
from app.product_revisions import product_revision, require_current_result
from app.runtime_store import RuntimeStateStore
from app.telegram_audience_decisions import audience_fingerprint
from app.telegram_search_languages import default_topic_language, search_languages
from app.telegram_search_requests import REFRESH_NAMESPACE, SEARCH_LOCK, TelegramSearchRequests
from app.telegram_search_surfaces import missing_surfaces
from app.telegram_searxng_client import SearxngClient, SearxngError
from app.telegram_searxng_demand import Demand, demand_for
from app.telegram_searxng_history import HISTORY, attempt_evidence, history_change, public_history
from app.telegram_searxng_limits import (
    PROJECT_GAP,
    SLOT,
    apply_refusal,
    project_due,
    reserve_slot,
    service_due,
)
from app.telegram_searxng_queries import choose_query
from app.telegram_searxng_reserve import (
    CAPACITY,
    SEARXNG_RUN,
    add_stats,
    can_release,
    release,
    reserve,
    verification_plan,
)

SEARXNG_SERVICE = "telegram_searxng_service"
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Context:
    key: str
    project: str
    scope: str
    product: dict
    segments: list
    languages: tuple[str, ...]
    allowed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Candidate(_Context):
    demand: Demand
    measured_at: str


def _context(store, key, project, now):
    if not TelegramSearchRequests(store).discovery_allowed(project, key, now=now):
        return None
    return saved_context(store, key, project)


def saved_context(store, key, project):
    """The project binding is independent of whether new requests are allowed right now."""
    owner = store.get("customer_acquisition_projects", project) or {}
    if owner.get("id") != project or owner.get("product_id") != key:
        return None
    mandate = store.get("growth_mandate", key) or {}
    allowed = missing_surfaces(mandate.get("allowed_actions") or [], 0, 0)
    saved = (store.get("product_intake", key) or {}).get("product") or {}
    if not allowed or saved.get("status") != "CONFIRMED" or str(saved.get("id")) != key:
        return None
    audience = store.get("icp_generation", key) or {}
    segments = audience.get("icps")
    if (
        not isinstance(segments, list) or not segments or str(audience.get("product_id")) != key
        or any(not isinstance(row, dict) or str(row.get("product_id")) != key for row in segments)
    ):
        return None
    try:
        require_current_result(store, key, audience.get("product_revision_id"))
    except KeyError:
        return None
    languages = search_languages(saved)
    connection = store.get("customer_telegram_connection", project) or {}
    binding = [
        key, project, owner.get("customer_account_id"), mandate.get("id"), mandate.get("version"),
        allowed, product_revision(saved), audience_fingerprint(segments), languages,
        connection.get("connected_at"), connection.get("telegram_user_id"),
    ]
    digest = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
    return _Context(key, project, digest, saved, segments,
                    languages or (default_topic_language(saved, segments[0]),), allowed)


def request_history(store, product_id, project_id, state, now):
    """The caller verifies sole ownership. A pause does not erase completed requests."""
    if not state.get("scope"):
        return None
    key, project = str(product_id), str(project_id)
    snapshot = store.get(HISTORY, key)
    if not snapshot:
        return None
    try:
        context = saved_context(store, key, project)
        if context and context.scope == state["scope"]:
            return public_history(snapshot, context, now)
    except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
        # Invalid evidence must not interrupt the rest of the Activity report.
        return None
    return None


def scheduled_scope(store, product_id, project_id, now):
    """Bind a stock measurement before discovery. Never infer one from an old release."""
    if project_id and get_settings().telegram_searxng_enabled:
        context = _context(store, str(product_id), str(project_id), now)
        return context.scope if context else None
    return None


def _candidate(store, key, now):
    run = store.get(REFRESH_NAMESPACE, key) or {}
    project = run.get("telegram_preflight_project_id")
    if not project or not run.get("telegram_searxng_scope"):
        return None
    ctx = _context(store, key, project, now)
    if not ctx or ctx.scope != run["telegram_searxng_scope"]:
        return None
    demand = demand_for(store, product_id=key, project_id=project, allowed=ctx.allowed, now=now)
    if demand is None:
        return None
    return _Candidate(key, project, ctx.scope, ctx.product, ctx.segments, ctx.languages, ctx.allowed,
                      demand, run["last_success_at"])


def _priority(candidate, state):
    # Give every new product a turn. A deeper shortage buys up to one slot
    # of priority, so busy projects cannot permanently starve smaller ones.
    last = timestamp(state.get("last_attempt_at"))
    fraction = min(1, candidate.demand.ready / candidate.demand.daily)
    return (last or datetime.min.replace(tzinfo=UTC)) + SLOT * fraction, candidate.key


def _query(candidate, state):
    return choose_query(
        candidate.product, candidate.segments, languages=candidate.languages,
        gaps=candidate.demand.gaps if isinstance(candidate, _Candidate) else candidate.allowed,
        state=state.get("rotation", {}),
    )


def _for_scope(candidate, prior, now):
    state = prior or {}
    if state.get("scope") == candidate.scope:
        return state
    # An edit invalidates old addresses, never the product's verification limit.
    return {
        "scope": candidate.scope, "project_id": candidate.project,
        "reserve": [], "reserve_size": 0, "stats_since": now.isoformat(),
        "release_due": state.get("release_due"),
    }


def collection_limit(ctx, prior, service, now):
    state = _for_scope(ctx, prior, now)
    if state["reserve_size"] >= CAPACITY:
        return {"reason": "RESERVE_FULL"}
    due = max(project_due(prior or {}), service_due(service or {}, now))
    if now < due:
        return {"reason": "COOLDOWN", "retry_at": due.isoformat()}
    return {}


def _collection_status(candidate, state, now, due):
    if not candidate.demand.gaps:
        return "ENOUGH_TARGETS"
    if state.get("scope") == candidate.scope and state.get("reserve_size", 0) >= CAPACITY:
        return "RESERVE_FULL"
    if now < due:
        return "WAITING"
    return "QUEUED"


def current_plan(store, product_id, project_id, *, now, paused=False):
    """Describe eligibility, never a request. No writes, claims, addresses or raw query text."""
    def blocked(reason):
        return {"collection": reason, "verification": reason}

    if not get_settings().telegram_searxng_enabled:
        return blocked("DISABLED")
    if paused:
        return blocked("PAUSED")
    key, project = str(product_id), str(project_id)
    run = store.get(REFRESH_NAMESPACE, key) or {}
    if not run.get("telegram_searxng_scope"):
        return blocked("AWAITING_SCAN")
    if run.get("telegram_preflight_project_id") != project:
        return blocked("UNAVAILABLE")
    completed = timestamp(run.get("last_success_at"))
    if completed and completed <= now - SNAPSHOT_DISPLAY_WINDOW:
        return blocked("STALE_SCAN")
    try:
        candidate = _candidate(store, key, now)
        if not candidate or candidate.project != project:
            return blocked("UNAVAILABLE")
        prior = store.get(SEARXNG_RUN, key) or {}
        if prior.get("project_id", project) != project:
            return blocked("UNAVAILABLE")
        state = prior if prior.get("scope") == candidate.scope else {}
        size = state.get("reserve_size", 0)
        entries = state.get("reserve", [])
        if (type(size) is not int or not isinstance(entries, list)
                or size != len(entries) or not 0 <= size <= CAPACITY):
            return blocked("UNAVAILABLE")
        service = store.get(SEARXNG_SERVICE, "instance") or {}
        due = max(project_due(prior), service_due(service, now))
        collection = _collection_status(candidate, state, now, due)
        if collection == "QUEUED" and not _query(candidate, state):
            collection = "NO_QUERY"
        verification, _ = verification_plan(store, candidate, prior, now)
        demand = candidate.demand
        plan = {
            "collection": collection, "verification": verification,
            "formats": list(demand.gaps), "daily": demand.daily, "reserve_size": size,
        }
        # A disabled format or a truncated list of pending items cannot prove a zero.
        if not run["telegram_target_selection"]["partial"]:
            if "CHANNEL" in candidate.allowed:
                plan["channels"] = demand.channels
            if "GROUP" in candidate.allowed:
                plan["groups"] = demand.groups
        if collection == "WAITING":
            plan["collection_after"] = due.isoformat()
        if verification == "WAITING":
            plan["verification_after"] = timestamp(prior["release_due"]).isoformat()
        return plan
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return blocked("UNAVAILABLE")


class SearxngExpansion:
    def __init__(self, store: RuntimeStateStore, *, enabled=False, client=None):
        self._store = store
        self.enabled = enabled
        self._client = client or SearxngClient()

    def pipeline_status(self, product, *, surface_gaps):
        """A foreground check never sends a web request or consumes the shared turn."""
        if not self.enabled or not surface_gaps:
            return None
        key = str(product.id)
        state = self._store.get(SEARXNG_RUN, key) or {}
        if state.get("reserve_size"):
            return {"status": "FREE_LEADS_PENDING", "attempted": False}
        # Only an actual completed empty result for this measurement can pass
        # the free-source gate. Paid discovery still has its own full checks.
        last = state.get("last_result") or {}
        if last.get("status") in {"NO_PUBLIC_LINKS", "NO_NEW_COMMUNITIES"}:
            current = _candidate(self._store, key, datetime.now(UTC))
            if (current and current.demand.needed and not state.get("collection_only")
                    and state.get("status") == last["status"] and last.get("attempted") is True
                    and state.get("scope") == current.scope
                    and state.get("measured_at") == current.measured_at
                    and last.get("surface") in surface_gaps):
                return {"status": last["status"], "attempted": False}
        return {"status": "NOT_DUE", "attempted": False}

    async def run_once(self, *, now=None):
        if not self.enabled:
            return None
        at = now or datetime.now(UTC)
        at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
        # The database lock is nonblocking and also covers processes with separate event loops.
        with runtime_advisory_lock(self._store, "searxng_worker_lock", "instance") as held:
            if not held:
                return {"status": "ALREADY_CLAIMED", "attempted": False}
            return await self._tick(at, fixed=now is not None)

    async def _tick(self, now, *, fixed):
        service = self._store.get(SEARXNG_SERVICE, "instance")
        due = service_due(service or {}, now)
        candidates = []
        for mandate in self._store.list_namespace("growth_mandate", match={"status": "ACTIVE"}):
            if "TELEGRAM" not in (mandate.get("allowed_platforms") or []):
                continue
            try:
                key = str(UUID(str(mandate.get("product_id"))))
                prior = self._store.get(SEARXNG_RUN, key)
                state = prior or {}
                if can_release(state, now):
                    with runtime_advisory_lock(self._store, SEARCH_LOCK, key) as acquired:
                        if not acquired:
                            continue
                        candidate = _candidate(self._store, key, now)
                        if candidate and candidate.demand.needed:
                            release(self._store, candidate, state, now)
                            prior = self._store.get(SEARXNG_RUN, key)
                            state = prior or {}
                if now < due or now < project_due(state):
                    continue
                candidate = _candidate(self._store, key, now)
                if not candidate or _collection_status(candidate, state, now, due) != "QUEUED":
                    continue
                candidates.append((_priority(candidate, state), candidate, prior))
            except (ValueError, TypeError, KeyError, AttributeError):
                # A corrupt snapshot cannot silently authorize discovery for that project.
                _LOG.warning("Skipped invalid SearXNG project snapshot")
        if now < due:
            return {"status": "NOT_DUE", "attempted": False, "next_attempt_at": due.isoformat()}
        for _, candidate, prior in sorted(candidates, key=lambda row: row[0]):
            state = _for_scope(candidate, prior, now)
            plan = _query(candidate, state)
            if plan:
                return await self._request(candidate, plan, prior, state, service, now if fixed else None)
        return {"status": "NO_QUERY", "attempted": False} if candidates else None

    async def collect_manual(self, context, *, now=None, run_id=None):
        """Under SEARCH_LOCK. Only collect links, never grant verification or paid fallback."""
        if not self.enabled:
            return {"status": "DISABLED", "attempted": False}
        with runtime_advisory_lock(self._store, "searxng_worker_lock", "instance") as held:
            if not held:
                return {"status": "ALREADY_CLAIMED", "attempted": False}
            at = now or datetime.now(UTC)
            key = context.key
            if _context(self._store, key, context.project, at) != context:
                return {"status": "STALE_SCOPE", "attempted": False}
            prior = self._store.get(SEARXNG_RUN, key)
            service = self._store.get(SEARXNG_SERVICE, "instance")
            if limit := collection_limit(context, prior, service, at):
                return {"status": limit["reason"], "attempted": False,
                        "next_attempt_at": limit.get("retry_at")}
            state = _for_scope(context, prior, at)
            if not (plan := _query(context, state)):
                return {"status": "NO_QUERY", "attempted": False}
            return await self._request(context, plan, prior, state, service, now, run_id=run_id)

    async def _request(self, candidate, plan, prior, state, service, fixed, *, run_id=None):
        now = fixed or datetime.now(UTC)
        key = candidate.key
        scheduled = isinstance(candidate, _Candidate)
        engine, claimed = reserve_slot(service or {}, prior or {}, now)
        attempt = {
            "engine": engine, "surface": plan.surface, "language": plan.language, "query_kind": plan.kind,
            "next_attempt_at": (now + PROJECT_GAP).isoformat(),
        }
        started = {
            **state, **attempt, "last_attempt_at": now.isoformat(), "status": "RUNNING",
            "rotation": plan.progress, "measured_at": candidate.measured_at if scheduled else None,
            "collection_only": not scheduled or not candidate.demand.needed,
        }
        if not self._store.replace_snapshots([
            (SEARXNG_RUN, key, prior, started), (SEARXNG_SERVICE, "instance", service, claimed),
        ]):
            return {"status": "ALREADY_CLAIMED", "attempted": False}

        def current():
            at = fixed or datetime.now(UTC)
            live = (_candidate(self._store, key, at) if scheduled
                    else _context(self._store, key, candidate.project, at))
            return live == candidate and self._store.get(SEARXNG_RUN, key) == started

        result = {**attempt, "attempted": False, "status": "STALE_SCOPE"}
        updated, shared = started, claimed
        extra, decisions = {}, {}
        # The pilot ownership check depends on account services that import discovery.
        from app.telegram_searxng_operator import capture_allowed, operator_change

        capture = capture_allowed(self._store, candidate)
        previews = []
        if current():
            result["attempted"] = True
            page = None
            try:
                params = {"query": plan.query, "language": plan.language, "engine": engine}
                if hasattr(self._client, "search_with_evidence"):
                    if capture:
                        params["capture"] = True
                    page = await self._client.search_with_evidence(**params)
                    extra["http_status"] = 200
                    handles = page.handles
                else:
                    # Handle-only transports do not establish the number of results before filtering.
                    handles = await self._client.search(**params)
            except SearxngError as exc:
                result["status"] = exc.status
                extra.update(http_status=exc.http_status, detail=exc.detail)
                shared, engine_due = apply_refusal(claimed, engine, exc, fixed or datetime.now(UTC))
                if engine_due:
                    result["engine_retry_at"] = engine_due
                elif shared["next_attempt_at"] != claimed["next_attempt_at"]:
                    extra["service_retry_at"] = shared["next_attempt_at"]
            except Exception:
                result["status"] = "UNAVAILABLE"
            else:
                if current():
                    updated, decisions = reserve(self._store, candidate, started, handles, plan, engine, now)
                    count = updated["reserve_size"] - len(started.get("reserve", ()))
                    if page is not None:
                        extra.update(result_count=page.result_count, rows=page.rows, truncated=page.truncated)
                        previews = page.previews
                    status = "RESERVED" if count else "NO_NEW_COMMUNITIES"
                    result.update(status=status if handles else "NO_PUBLIC_LINKS", found_count=len(handles),
                                  reserved_count=count, reserve_size=updated["reserve_size"])
        # The shared wait survives changes to project ownership or settings.
        completed = fixed or datetime.now(UTC)
        if shared != claimed:
            self._store.compare_and_swap(SEARXNG_SERVICE, "instance", claimed, shared)
        result.update(recorded_at=completed.isoformat(),
                      next_attempt_at=max(project_due(started), service_due(shared, completed)).isoformat())
        history = []
        if result["attempted"]:
            entry = attempt_evidence(candidate, result, now, completed, plan, extra, decisions)
            if scheduled:
                success = "found_count" in result
                updated = add_stats(updated, plan.kind, attempts=1, completed=int(success),
                                    errors=int(not success), reserved=result.get("reserved_count", 0))
                updated["last_result"] = result
                history.append(history_change(self._store, candidate, entry, now, completed))
            else:
                result["evidence"] = entry
            # Never attach original search hits to the shared state or customer journal.
            if capture and result["status"] != "STALE_SCOPE":
                history.append(operator_change(
                    self._store, candidate, entry, previews, started=now, completed=completed,
                    scheduled=scheduled, run_id=run_id,
                ))
        changes = [(SEARXNG_RUN, key, started, {**updated, "status": result["status"]})]
        changes.extend(change for change in history if change)
        if not self._store.replace_snapshots(changes):
            _LOG.warning("SearXNG result changed before the attempt could be recorded")
            if not scheduled:
                return {"status": "STALE_SCOPE", "attempted": result["attempted"]}
        return result


async def scheduled_searxng(store):
    """This optional source must never break the existing worker or log raw request data."""
    try:
        await SearxngExpansion(store, enabled=get_settings().telegram_searxng_enabled).run_once()
    except Exception as exc:
        _LOG.warning("SearXNG maintenance failed (%s)", type(exc).__name__)
