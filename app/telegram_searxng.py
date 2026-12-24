"""Find public Telegram addresses with an independent, bounded SearXNG query."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.customer_telegram_activity import timestamp
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore
from app.telegram_audience_decisions import audience_fingerprint
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_public_post_links import is_community_candidate
from app.telegram_search_languages import default_topic_language, localized_topics
from app.telegram_search_requests import TelegramSearchRequests
from app.telegram_search_rotation import assert_language_selection
from app.telegram_search_surfaces import missing_surfaces, preferred_surface
from app.telegram_searxng_client import SearxngClient, SearxngError

SEARXNG_RUN = "telegram_searxng_discovery"
SEARXNG_SERVICE = "telegram_searxng_service"
_INTERVAL = timedelta(hours=6)
_ENGINES = ("duckduckgo", "bing")
_WIDE = {
    ("ru", "CHANNEL"): "наш телеграм", ("ru", "GROUP"): "чат участников",
    ("en", "CHANNEL"): "telegram community", ("en", "GROUP"): "telegram group",
}


@dataclass(frozen=True, slots=True)
class _Scope:
    project: str
    mandate: tuple
    revision: str
    audience: str | None
    languages: tuple[str, ...]
    gaps: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Plan:
    query: str
    language: str
    surface: str
    engine: str
    cursor: int


def _queries(product, segments, language, surface):
    # The query vocabulary is the same as native discovery. Pass only names
    # and short titles, never the brief, customer URLs, posts or private hints.
    profile = {"telegram_search_languages": [language]}
    terms = {}
    for source, segment in [
        ({**profile, "name": product.name}, {}),
        *((profile, {"title": row.get("title")}) for row in segments[:12]),
    ]:
        topics = localized_topics(source, segment, language)
        if topics:
            topic = topics[1 if surface == "CHANNEL" else 0]
            anchor, noun = topic.rsplit(" ", 1)
            if len(anchor) >= 3:
                terms.setdefault(anchor.casefold(), (anchor, noun))
    queries = []
    for anchor, noun in terms.values():
        simple = f'site:t.me "{anchor}" {noun}'
        if surface == "CHANNEL":
            alternative = f'site:t.me/s/ "{anchor}"'
        else:
            discussion = "обсуждение" if language == "ru" else "discussion"
            alternative = f'site:t.me "{anchor}" {discussion}'
        wide = f'"{anchor}" "{_WIDE[language, surface]}"'
        queries.append((simple, alternative, wide))
    # Try each template in the first three turns, even with many segments.
    # Shift the template on the next lap so every topic gets all three.
    shift = len(queries) % 3 or 1
    return [
        variants[(position + lap * shift) % 3]
        for lap in range(3) for position, variants in enumerate(queries)
    ]


def _choose(product, segments, scope, state):
    surface = preferred_surface(scope.gaps, state.get("surface"))
    languages = list(scope.languages)
    last = state.get("languages", {}).get(surface)
    if last in languages:
        languages.append(languages.pop(languages.index(last)))
    for language in languages:
        queries = _queries(product, segments, language, surface)
        if not queries:
            continue
        index = state.get("cursors", {}).get(f"{surface}:{language}", 0)
        # Shift the paired engine after a full cycle, including even-sized rotations.
        offset = scope.languages.index(language) + (surface == "GROUP")
        engine = _ENGINES[(offset + index % len(queries) + index // len(queries)) % 2]
        return _Plan(queries[index % len(queries)], language, surface, engine, index)
    return None


def _after(now, seconds):
    try:
        return now + timedelta(seconds=seconds)
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


class SearxngExpansion:
    """One query per active product per interval. No native or paid search is initiated here."""

    def __init__(self, store: RuntimeStateStore, *, enabled=False, client=None):
        self._store = store
        self.enabled = enabled
        self._client = client or SearxngClient()

    def _context(self, product, gaps, now):
        key = str(product.id)
        projects = [
            row for row in self._store.list_namespace(
                "customer_acquisition_projects", match={"product_id": key},
            )
            if not row.get("deleted_at")
        ]
        if len(projects) != 1 or not projects[0].get("id"):
            return None
        project = str(projects[0]["id"])
        if not TelegramSearchRequests(self._store).discovery_allowed(project, product.id, now=now):
            return None
        mandate = self._store.get("growth_mandate", key) or {}
        allowed = missing_surfaces(mandate.get("allowed_actions") or [], 0, 0)
        surfaces = tuple(s for s in allowed if s in gaps)
        saved = (self._store.get("product_intake", key) or {}).get("product") or {}
        if not surfaces or saved.get("status") != "CONFIRMED" or str(saved.get("id")) != key:
            return None
        audience = self._store.get("icp_generation", key) or {}
        segments = audience.get("icps") or []
        if (
            not isinstance(segments, list) or not segments or str(audience.get("product_id")) != key
            or any(not isinstance(row, dict) or str(row.get("product_id")) != key for row in segments)
        ):
            return None
        try:
            revision = assert_source_current(self._store, product)
            require_current_result(self._store, product.id, audience.get("product_revision_id"))
            languages = assert_language_selection(self._store, product)
        except (ValueError, KeyError):
            return None
        return _Scope(
            project, (mandate.get("id"), mandate.get("version")), revision, audience_fingerprint(segments),
            languages or (default_topic_language(saved, segments[0]),), surfaces,
        ), segments

    def _stage(self, pid, scope, handles, now):
        registry = TelegramCommunityRegistry(self._store)
        restrictions = TelegramCommunityRestrictionMemory(self._store)
        added = 0
        for handle in handles:
            if not is_community_candidate(handle) or restrictions.get(scope.project, handle):
                continue
            if registry.stage_public_handle_if_new(
                product_id=pid, handle=handle, title=handle, kind="UNKNOWN",
                metadata={
                    "source_type": "SEARXNG", "searxng_observed_at": now.isoformat(),
                },
            ):
                added += 1
                if added >= 3:
                    break
        return added

    async def replenish(self, product, *, surface_gaps, now=None):
        if not self.enabled or not surface_gaps:
            return None
        checked = now or datetime.now(UTC)
        checked = checked.astimezone(UTC) if checked.tzinfo else checked.replace(tzinfo=UTC)
        ctx = self._context(product, surface_gaps, checked)
        if ctx is None:
            return None
        scope, segments = ctx
        key = str(product.id)
        prior = self._store.get(SEARXNG_RUN, key)
        state = prior or {}
        # A single shared endpoint may have asked the entire installation to wait.
        shared = self._store.get(SEARXNG_SERVICE, "instance")
        earliest = datetime.min.replace(tzinfo=UTC)
        due = max(timestamp(item.get("next_attempt_at")) or earliest for item in (state, shared or {}))
        if checked < due:
            return {"status": "NOT_DUE", "attempted": False, "next_attempt_at": due.isoformat()}
        plan = _choose(product, segments, scope, state)
        if plan is None:
            return {"status": "NO_QUERY", "attempted": False}

        # Claim before the HTTP call. Repeated workers, midnight, and changes
        # to the project or the language cannot reset the six-hour clock.
        local_due = checked + _INTERVAL
        attempt = {
            "engine": plan.engine, "surface": plan.surface, "language": plan.language,
            "next_attempt_at": local_due.isoformat(),
        }
        started = {
            **attempt, "last_attempt_at": checked.isoformat(), "status": "RUNNING",
            "languages": {**state.get("languages", {}), plan.surface: plan.language},
            "cursors": {
                **state.get("cursors", {}), f"{plan.surface}:{plan.language}": plan.cursor + 1,
            },
        }
        # Prevent simultaneous requests from different projects sharing this instance.
        lease = {"next_attempt_at": (checked + timedelta(seconds=30)).isoformat()}
        if not self._store.replace_snapshots([
            (SEARXNG_RUN, key, prior, started), (SEARXNG_SERVICE, "instance", shared, lease),
        ]):
            return {"status": "ALREADY_CLAIMED", "attempted": False}

        def current():
            latest = self._context(product, surface_gaps, checked if now is not None else datetime.now(UTC))
            return latest is not None and latest[0] == scope and self._store.get(SEARXNG_RUN, key) == started

        result = {**attempt, "attempted": False, "status": "STALE_SCOPE"}
        release_at = checked
        if current():
            result["attempted"] = True
            try:
                handles = await self._client.search(
                    query=plan.query, language=plan.language, engine=plan.engine,
                )
            except SearxngError as exc:
                result["status"] = exc.status
                # A local or upstream refusal is not an empty result. No fallback
                # engine on this attempt, and never shorten the provider's wait.
                retry = exc.retry_after_seconds or 0
                if exc.status in {"RATE_LIMITED", "BLOCKED"}:
                    retry = max(retry, 86400)
                if retry:
                    retry_at = _after(checked if now is not None else datetime.now(UTC), retry)
                    result["next_attempt_at"] = max(local_due, retry_at).isoformat()
                    release_at = retry_at
            except Exception:
                # Do not leak a request, URL, headers or response into the stage ledger.
                result["status"] = "UNAVAILABLE"
            else:
                if current():
                    added = self._stage(product.id, scope, handles, checked)
                    status = "STAGED_UNVERIFIED" if added else "NO_NEW_COMMUNITIES"
                    result.update(status=status if handles else "NO_PUBLIC_LINKS",
                                  staged_count=added, found_count=len(handles))
        # Release the short in-flight lock for other products even during
        # this product's own cooldown. A server-specified wait applies to all.
        self._store.compare_and_swap(
            SEARXNG_SERVICE, "instance", lease, {"next_attempt_at": release_at.isoformat()},
        )
        self._store.compare_and_swap(SEARXNG_RUN, key, started, {**started, **result})
        return result
