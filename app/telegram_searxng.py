"""The recurring worker owns one shared, demand-driven SearXNG queue."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.customer_telegram_communities import SNAPSHOT_DISPLAY_WINDOW
from app.database_advisory_lock import runtime_advisory_lock
from app.product_revisions import product_revision, require_current_result
from app.runtime_store import RuntimeStateStore
from app.telegram_audience_decisions import audience_fingerprint
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_public_post_links import is_community_candidate
from app.telegram_search_experiment import Window
from app.telegram_search_languages import default_topic_language, search_languages
from app.telegram_search_requests import REFRESH_NAMESPACE, SEARCH_LOCK, TelegramSearchRequests
from app.telegram_search_surfaces import missing_surfaces
from app.telegram_searxng_client import SearxngClient, SearxngError
from app.telegram_searxng_demand import VERIFICATION_BATCH, Demand, demand_for
from app.telegram_searxng_history import HISTORY, attempt_evidence, history_change, public_history
from app.telegram_searxng_limits import (
    ENGINES,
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
    pending_checks,
    release,
    reserve,
    verification_plan,
)
from app.telegram_shadow_policy import expand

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
    window: Window | None = None
    stock: Demand | None = None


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


def _candidate(store, key, now, *, explain=False):
    run = store.get(REFRESH_NAMESPACE, key) or {}
    project = run.get("telegram_preflight_project_id")
    if not project or not run.get("telegram_searxng_scope"):
        return None
    ctx = _context(store, key, project, now)
    if not ctx or ctx.scope != run["telegram_searxng_scope"]:
        return None
    demand = demand_for(store, product_id=key, project_id=project, allowed=ctx.allowed, now=now)
    if demand is None or (not explain and demand.stock and demand.stock.partial):
        return None
    return _Candidate(key, project, ctx.scope, ctx.product, ctx.segments, ctx.languages, ctx.allowed,
                      demand, run["last_success_at"])


def _scheduled(store, key, prior, now, *, action):
    """Bind an actual worker turn. An expired tag never falls back to a regular search."""
    from app import telegram_search_ab as ab

    candidate = _candidate(store, key, now, explain=action == "PLAN")
    if not candidate:
        return None
    run = store.get(REFRESH_NAMESPACE, key) or {}
    window = ab.current(store, key, candidate.project, now)
    if window is None:
        return None if "telegram_ab_window" in run else candidate
    started, measured = timestamp(run.get("attempted_at")), timestamp(run.get("last_success_at"))
    if (
        run.get("telegram_ab_window") != ab.tag(window) or run.get("manual_search")
        or run.get("status") != "REFRESHED" or run.get("product_id") != key
        or run.get("telegram_preflight_project_id") != candidate.project
        or run.get("telegram_searxng_scope") != candidate.scope
        or run.get("last_success_at") != candidate.measured_at or not started or not measured
        or not window.start <= started <= measured <= now < window.end
        or prior.get("project_id", candidate.project) != candidate.project
    ):
        return None
    state = _for_scope(candidate, prior, now)
    size, entries = state.get("reserve_size", 0), state.get("reserve", [])
    if (type(size) is not int or not isinstance(entries, list)
            or size != len(entries) or not 0 <= size <= CAPACITY):
        return None
    if window.arm == "A":
        return replace(candidate, window=window)
    if action == "PLAN":
        # The stock-based public plan cannot explain B's discovery target or window limits.
        return None

    # Keep true publication stock for fair scheduling. B only changes the batch and formats.
    demand = Demand(gaps=candidate.allowed, channels=0, groups=0, daily=VERIFICATION_BATCH)
    proposed = replace(candidate, demand=demand, stock=candidate.demand, window=window)
    earliest = timestamp(run.get("next_attempt_at"))
    if run.get("next_attempt_at") is not None and not earliest:
        return None
    verify, _ = verification_plan(store, proposed, prior, now)
    # The shared slot and project cooldown are checked before collection, never before verification.
    step, _ = expand(
        stage="WEB", reserve=size, pending=pending_checks(store, candidate, now, limit=VERIFICATION_BATCH),
        batch_size=VERIFICATION_BATCH, collect=_collection_status(proposed, state, now, project_due(prior)),
        verify=verify, paused=research_flood_wait_until(store, now=now, clear_expired=False) is not None,
        minutes_left=int((window.end - max(now, earliest or now)).total_seconds() // 60),
        lead_minutes=15 if size else 30,
    )
    return proposed if step == action else None


def _priority(candidate, state):
    # Give every new product a turn. A deeper shortage buys up to one slot
    # of priority, so busy projects cannot permanently starve smaller ones.
    last = timestamp(state.get("last_attempt_at"))
    stock = candidate.stock or candidate.demand
    fraction = min(1, stock.ready / stock.daily)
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


def collection_limit(ctx, prior, service, now, *, engines=ENGINES):
    state = _for_scope(ctx, prior, now)
    if state["reserve_size"] >= CAPACITY:
        return {"reason": "RESERVE_FULL"}
    due = max(project_due(prior or {}), service_due(service or {}, now, engines=engines))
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
        prior = store.get(SEARXNG_RUN, key) or {}
        candidate = _scheduled(store, key, prior, now, action="PLAN")
        if not candidate or candidate.project != project:
            return blocked("UNAVAILABLE")
        if prior.get("project_id", project) != project:
            return blocked("UNAVAILABLE")
        state = prior if prior.get("scope") == candidate.scope else {}
        size = state.get("reserve_size", 0)
        entries = state.get("reserve", [])
        if (type(size) is not int or not isinstance(entries, list)
                or size != len(entries) or not 0 <= size <= CAPACITY):
            return blocked("UNAVAILABLE")
        stock = candidate.demand.stock
        if stock and stock.partial:
            return {**blocked("UNAVAILABLE"), "stock": stock.public(), "reserve_size": size}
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
        if stock:
            plan["stock"] = stock.public()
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

    def has_current_reserve(self, product, *, surface_gaps):
        """Do not open a hub-history slot while a correctly scoped web backlog exists."""
        if not self.enabled or not surface_gaps:
            return False
        key = str(product.id)
        state = self._store.get(SEARXNG_RUN, key) or {}
        project = state.get("project_id")
        entries = state.get("reserve")
        size = state.get("reserve_size")
        if (not isinstance(project, str) or not isinstance(entries, list)
                or type(size) is not int or not 0 < size <= CAPACITY or len(entries) != size
                or not any(
                    isinstance(row, dict) and isinstance(row.get("handle"), str)
                    and is_community_candidate(row["handle"]) for row in entries
                )):
            return False
        try:
            context = saved_context(self._store, key, project)
            return bool(context and context.scope == state.get("scope"))
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            return False

    async def run_once(self, *, now=None):
        at = now or datetime.now(UTC)
        at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
        # The database lock is nonblocking and also covers processes with separate event loops.
        with runtime_advisory_lock(self._store, "searxng_worker_lock", "instance") as held:
            if not held:
                return {"status": "ALREADY_CLAIMED", "attempted": False}
            from app.telegram_search_shadow import finish_web, observe_web
            from app.telegram_searxng_priority import dispatch, scheduled_guard

            fixed = now is not None
            guard = scheduled_guard(self._store)
            if not self.enabled:
                await dispatch(self, at, fixed=fixed)  # Cancel pending intents without doing discovery.
                return None
            observation = observe_web(self._store, at)
            service = self._store.get(SEARXNG_SERVICE, "instance")
            due = service_due(service or {}, at)
            # Local verification may free the last reserve place. Decide HTTP priority
            # after that transfer and before any scheduled claim, across all projects.
            candidates = self._candidates(at, fixed=fixed, due=due)
            manual, windows = await dispatch(self, at if fixed else datetime.now(UTC), fixed=fixed)
            if manual:
                return manual
            result = await self._collect(candidates, service, due, at, fixed=fixed,
                                         windows=windows, guard=guard)
            if observation is not None:
                finish_web(self._store, observation, at if fixed else datetime.now(UTC))
            return result

    def _candidates(self, now, *, fixed, due):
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
                        at = now if fixed else datetime.now(UTC)
                        candidate = _scheduled(self._store, key, state, at, action="VERIFY")
                        if candidate and candidate.demand.needed:
                            def authorized(ctx=candidate, snapshot=state):
                                checked = now if fixed else datetime.now(UTC)
                                return _scheduled(self._store, ctx.key, snapshot, checked,
                                                  action="VERIFY") == ctx

                            release(self._store, candidate, state, at,
                                    guard=authorized)
                            if candidate.window and candidate.window.arm == "B":
                                continue  # Verification takes the entire B turn.
                            prior = self._store.get(SEARXNG_RUN, key)
                            state = prior or {}
                if now < due or now < project_due(state):
                    continue
                candidate = _scheduled(self._store, key, state, now, action="COLLECT")
                if not candidate or _collection_status(candidate, state, now, due) != "QUEUED":
                    continue
                candidates.append((_priority(candidate, state), candidate, prior))
            except (ValueError, TypeError, KeyError, AttributeError):
                # A corrupt snapshot cannot silently authorize discovery for that project.
                _LOG.warning("Skipped invalid SearXNG project snapshot")
        return candidates

    async def _collect(self, candidates, service, due, now, *, fixed, windows, guard):
        from app.telegram_searxng_priority import would_delay

        if now < due:
            return {"status": "NOT_DUE", "attempted": False, "next_attempt_at": due.isoformat()}
        status = "NO_QUERY"
        for _, candidate, prior in sorted(candidates, key=lambda row: row[0]):
            state = _for_scope(candidate, prior, now)
            plan = _query(candidate, state)
            if plan:
                at = now if fixed else datetime.now(UTC)
                if would_delay(self._store, windows, at, service or {}, candidate.key, state):
                    status = "NOT_DUE"
                    continue
                result = await self._request(candidate, plan, prior, state, service, now if fixed else None,
                                             changes=[guard])
                if result is not None:
                    return result
                status = "NOT_DUE"
        return {"status": status, "attempted": False} if candidates else None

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

    async def _request(self, candidate, plan, prior, state, service, fixed, *,
                       run_id=None, changes=(), guard=None):
        now = fixed or datetime.now(UTC)
        key = candidate.key
        from app import telegram_search_ab as ab

        scheduled = isinstance(candidate, _Candidate)
        window = candidate.window if scheduled else None
        engine, claimed = reserve_slot(service or {}, prior or {}, now)
        attempt = {
            "engine": engine, "surface": plan.surface, "language": plan.language, "query_kind": plan.kind,
            "next_attempt_at": (now + PROJECT_GAP).isoformat(),
        }
        started = {
            **state, **attempt, "last_attempt_at": now.isoformat(), "status": "RUNNING",
            "rotation": plan.progress, "measured_at": candidate.measured_at if scheduled else None,
            "collection_only": not scheduled or candidate.stock is not None or not candidate.demand.needed,
        }
        changes = [*changes, (SEARXNG_RUN, key, prior, started),
                   (SEARXNG_SERVICE, "instance", service, claimed)]
        if window:
            if (_scheduled(self._store, key, prior or {}, now, action="COLLECT") != candidate
                    or not ab.reserve_request(self._store, window, "web", now, changes=changes)):
                # No shared turn was claimed. Leave it for the next eligible project.
                return None
        elif not self._store.replace_snapshots(changes):
            return {"status": "ALREADY_CLAIMED", "attempted": False}

        def current():
            at = fixed or datetime.now(UTC)
            live = (_scheduled(self._store, key, prior or {}, at, action="COLLECT") if scheduled
                    else _context(self._store, key, candidate.project, at))
            return (live == candidate and self._store.get(SEARXNG_RUN, key) == started
                    and (guard is None or guard(at)))

        result = {**attempt, "attempted": False, "status": "STALE_SCOPE"}
        updated, shared = started, claimed
        extra, decisions = {}, {}
        known = False
        # The pilot ownership check depends on account services that import discovery.
        from app.telegram_searxng_operator import capture_allowed, operator_change

        capture = capture_allowed(self._store, candidate)
        previews, bing_trace = [], {}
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
                bing_trace = exc.bing_trace
                known = exc.http_status is not None or exc.status not in {"TIMEOUT", "UNAVAILABLE"}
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
                    known = True
                    updated, decisions = reserve(self._store, candidate, started, handles, plan, engine, now)
                    count = updated["reserve_size"] - len(started.get("reserve", ()))
                    if page is not None:
                        extra.update(result_count=page.result_count, rows=page.rows, truncated=page.truncated)
                        previews = getattr(page, "previews", [])
                        bing_trace = getattr(page, "bing_trace", {})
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
                try:
                    history.append(operator_change(
                        self._store, candidate, entry, previews, started=now, completed=completed,
                        scheduled=scheduled, run_id=run_id, bing_trace=bing_trace,
                    ))
                except Exception:
                    # Only preparation is optional. Never retry a failed or ambiguous transaction.
                    _LOG.warning("SearXNG private evidence unavailable")
        changes = [(SEARXNG_RUN, key, started, {**updated, "status": result["status"]})]
        changes.extend(change for change in history if change)
        if window and not current():
            # Do not carry late responses or evidence into another arm or a changed project.
            self._store.compare_and_swap(SEARXNG_RUN, key, started, {**started, "status": "STALE_SCOPE"})
            return {"status": "STALE_SCOPE", "attempted": result["attempted"]}
        if not self._store.replace_snapshots(changes):
            _LOG.warning("SearXNG result changed before the attempt could be recorded")
            if not scheduled:
                return {"status": "STALE_SCOPE", "attempted": result["attempted"]}
        elif window and known:
            ab.finish_request(self._store, window, "web", completed)
        return result


async def scheduled_searxng(store):
    """This optional source must never break the existing worker or log raw request data."""
    try:
        await SearxngExpansion(store, enabled=get_settings().telegram_searxng_enabled).run_once()
    except Exception as exc:
        _LOG.warning("SearXNG maintenance failed (%s)", type(exc).__name__)
