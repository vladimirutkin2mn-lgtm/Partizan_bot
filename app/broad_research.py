from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from urllib.parse import urlparse
from uuid import UUID, uuid5

from pydantic import BaseModel, Field

from app.database_advisory_lock import runtime_advisory_lock
from app.distribution_types import DistributionPlatform
from app.openai_usage import openai_usage_context
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ICPGenerationResponse, ICPView, ProductProfileView
from app.search import (
    DiscoveryQuery,
    MockSearchProvider,
    OpenAIWebSearchProvider,
    SearchHit,
    SearchProvider,
    SourceClass,
    TelegramPreviewQuery,
    get_search_provider,
)
from app.telegram_free_preview import telegram_preview
from app.telegram_preview_evidence import PreviewAttempt, evaluate_hit, save_attempt
from app.telegram_search_rotation import assert_language_selection

BROAD_RESEARCH_NAMESPACE = "broad_research_maps"
BROAD_WEB_QUERY_NAMESPACE = "broad_web_query_results"
_BROAD_WEB_RESEARCH_INFLIGHT = "broad_web_research_inflight"
PLATFORM_PREVIEW_ATTEMPTS_NAMESPACE = "customer_starting_move_search_attempts"
_PLATFORM_QUERY_COOLDOWN = timedelta(days=1)
_WEB_RESULT_TTL = timedelta(days=1)
_PREVIEW_QUERY_LIMIT = 6
_BROAD_WEB_HIT_LIMIT = 2
_BROAD_RESEARCH_UUID_NAMESPACE = UUID("5aa1e843-17ee-45b2-99bb-30e91d6efe28")


class ResearchSurface(StrEnum):
    CREATOR = "CREATOR"
    MEDIA = "MEDIA"
    PARTNERSHIP = "PARTNERSHIP"
    SEARCH = "SEARCH"
    DIRECTORY = "DIRECTORY"
    COMMUNITY = "COMMUNITY"


class ResearchExecutionStatus(StrEnum):
    RESEARCH_ONLY = "RESEARCH_ONLY"
    OUTREACH_POSSIBLE = "OUTREACH_POSSIBLE"
    MANUAL_HANDOFF = "MANUAL_HANDOFF"


class PreviewResearchUnavailableError(RuntimeError):
    """Raised when real public-web research cannot run at all."""


class BroadResearchUnavailableError(RuntimeError):
    """The search did not establish whether public evidence is available."""


class PreviewSearchCooldown(Exception):
    def __init__(self, retry_at: datetime):
        super().__init__(retry_at.isoformat())
        self.retry_at = retry_at


class BroadResearchEvidenceView(BaseModel):
    query: str = Field(min_length=1, max_length=800)
    title: str = Field(min_length=1, max_length=500)
    url: str = Field(min_length=1, max_length=2000)
    snippet: str = Field(default="", max_length=1200)


class BroadResearchOpportunityView(BaseModel):
    id: UUID
    product_id: UUID
    icp_id: UUID
    surface: ResearchSurface
    kind: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=500)
    url: str | None = Field(default=None, max_length=2000)
    rationale: str = Field(min_length=1, max_length=1200)
    relevance_score: float = Field(ge=0, le=100)
    execution_status: ResearchExecutionStatus
    execution_requirement: str = Field(min_length=1, max_length=500)
    provenance: list[BroadResearchEvidenceView] = Field(min_length=1)


class BroadResearchMapView(BaseModel):
    product_id: UUID
    product_revision_id: str | None = None
    icp_count: int = Field(ge=1)
    opportunity_count: int = Field(ge=0)
    opportunities: list[BroadResearchOpportunityView] = Field(default_factory=list)
    successful_query_count: int | None = Field(default=None, ge=0)


@dataclass(frozen=True, slots=True)
class _ResearchQuery:
    surface: ResearchSurface
    kind: str
    icp: ICPView
    discovery_query: DiscoveryQuery


_SURFACE_EXECUTION = {
    ResearchSurface.CREATOR: (
        ResearchExecutionStatus.OUTREACH_POSSIBLE,
        (
            "Partizan may prepare outreach, but contact access, review and recipient "
            "consent/response are still required."
        ),
    ),
    ResearchSurface.MEDIA: (
        ResearchExecutionStatus.OUTREACH_POSSIBLE,
        (
            "Partizan may prepare outreach or a pitch; publication access and editorial "
            "approval are not implied."
        ),
    ),
    ResearchSurface.PARTNERSHIP: (
        ResearchExecutionStatus.OUTREACH_POSSIBLE,
        "Partnership or affiliate execution requires contact, commercial agreement and partner approval.",
    ),
    ResearchSurface.SEARCH: (
        ResearchExecutionStatus.RESEARCH_ONLY,
        "This is a Search/SEO research cluster, not a connected advertising or publishing integration.",
    ),
    ResearchSurface.DIRECTORY: (
        ResearchExecutionStatus.MANUAL_HANDOFF,
        (
            "Listing or review-site placement requires the site's own submission/account "
            "process or a manual handoff."
        ),
    ),
    ResearchSurface.COMMUNITY: (
        ResearchExecutionStatus.MANUAL_HANDOFF,
        (
            "This public community is research evidence only until a permissioned Partizan "
            "execution path exists for it."
        ),
    ),
}

_PLATFORM_RESEARCH = {
    DistributionPlatform.REDDIT: (
        ResearchSurface.COMMUNITY,
        "PUBLIC_COMMUNITY",
        SourceClass.COMMUNITY,
        "Reddit communities discussions site:reddit.com",
        ("reddit.com",),
    ),
    DistributionPlatform.TELEGRAM: (
        ResearchSurface.COMMUNITY,
        "PUBLIC_COMMUNITY",
        SourceClass.COMMUNITY,
        "Telegram channels communities discussions site:t.me",
        ("t.me", "telegram.me"),
    ),
    DistributionPlatform.INSTAGRAM: (
        ResearchSurface.CREATOR,
        "CREATOR_PROFILE",
        SourceClass.CREATOR,
        "Instagram creators audiences content site:instagram.com",
        ("instagram.com",),
    ),
    DistributionPlatform.TIKTOK: (
        ResearchSurface.CREATOR,
        "CREATOR_PROFILE",
        SourceClass.CREATOR,
        "TikTok creators audiences content site:tiktok.com",
        ("tiktok.com",),
    ),
}


class BroadResearchService:
    """Discover public-web growth surfaces without creating execution permissions."""

    def __init__(
        self,
        store: RuntimeStateStore,
        search_provider: SearchProvider | None = None,
    ) -> None:
        self._store = store
        self._search_provider = search_provider

    def get(self, product_id: UUID) -> BroadResearchMapView | None:
        payload = self._store.get(BROAD_RESEARCH_NAMESPACE, str(product_id))
        if payload is None:
            return None
        result = BroadResearchMapView.model_validate(payload)
        try:
            require_current_result(self._store, product_id, result.product_revision_id)
        except KeyError:
            return None
        if not result.opportunities and not result.successful_query_count:
            # Older empty maps could have been written after all provider calls failed.
            return None
        return result

    async def discover_preview(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        *,
        attempts: list[dict] | None = None,
    ) -> BroadResearchOpportunityView | None:
        """Return one bounded real public-web opportunity for the free scan.

        The free scan never falls back to synthetic evidence. If search runs but no
        evidence-backed opportunity is strong enough, return None so the customer
        flow can say that more research is needed. If real web search cannot run at all,
        raise PreviewResearchUnavailableError and keep that state distinct.
        """
        if not icp_result.icps:
            return None
        provider = self._search_provider or get_search_provider()
        if isinstance(provider, MockSearchProvider):
            raise PreviewResearchUnavailableError("Public-web research is not configured.")

        revision = assert_source_current(self._store, product)
        preferred = (
            ResearchSurface.COMMUNITY,
            ResearchSurface.DIRECTORY,
            ResearchSurface.CREATOR,
            ResearchSurface.MEDIA,
            ResearchSurface.PARTNERSHIP,
            ResearchSurface.SEARCH,
        )
        telegram = telegram_preview(self._store, product, icp_result.icps[0])
        if telegram:
            require_current_result(self._store, product.id, getattr(icp_result, "product_revision_id", None))
            queries = [
                _ResearchQuery(ResearchSurface.COMMUNITY, "PUBLIC_COMMUNITY", icp, request)
                for icp, request in telegram.queries(icp_result.icps)
            ]
        else:
            queries = []
            for icp in icp_result.icps:
                by_surface = {query.surface: query for query in self._queries(product, icp)}
                queries.extend(by_surface[surface] for surface in preferred)
        requests = self._unique_web_queries(provider, queries, task="preview_scan")
        attempted, failed = 0, 0
        with runtime_advisory_lock(self._store, _BROAD_WEB_RESEARCH_INFLIGHT, str(product.id)) as acquired:
            if not acquired:
                raise RuntimeError("Public-web research is already running for this product.")
            history = self._web_history(product.id, revision)
            if telegram:
                # Check reusable evidence before spending any of the six new requests.
                requests = dict(sorted(requests.items(), key=lambda pair: pair[0] not in history))
            with openai_usage_context("preview_scan", product.id):
                for key, query in requests.items():
                    if key not in history:
                        if attempted == _PREVIEW_QUERY_LIMIT:
                            break
                        attempted += 1
                    attempt = None
                    if telegram and attempts is not None:
                        request = query.discovery_query
                        attempt = PreviewAttempt(
                            rank=query.icp.rank, query=request.query, language=request.language,
                            surface=request.surface, cached=key in history,
                        )
                        started = time.perf_counter()
                    try:
                        hits = await self._public_web_search(
                            provider, query, key, history, product.id, revision,
                            telegram=telegram, attempt=attempt,
                        )
                    except Exception:
                        if key not in history:
                            failed += 1
                        continue
                    finally:
                        if attempt is not None:
                            attempt.duration_ms = round((time.perf_counter() - started) * 1000)
                            save_attempt(attempts, attempt)
                        if telegram:
                            assert_source_current(self._store, product)
                            assert_language_selection(self._store, product)
                    if hits:
                        if query.surface == ResearchSurface.SEARCH:
                            return self._search_cluster(product, query, hits)
                        return self._hit_opportunity(product, query, hits[0])
        if attempted and attempted == failed:
            raise PreviewResearchUnavailableError(
                "Public-web research is temporarily unavailable."
            )
        return None

    @staticmethod
    def _unique_web_queries(
        provider: SearchProvider, queries: list[_ResearchQuery], *, task: str,
    ) -> dict[str, _ResearchQuery]:
        unique = {}
        options = provider.request_options(task=task) if isinstance(provider, OpenAIWebSearchProvider) else {}
        for query in queries:
            args = [
                type(provider).__name__, options,
                query.discovery_query.source_class.value, query.discovery_query.query, _BROAD_WEB_HIT_LIMIT,
            ]
            if isinstance(query.discovery_query, TelegramPreviewQuery):
                # Old filtered-empty rows cannot be rechecked after a citation or prompt change.
                args.append("telegram-preview-citations-v2")
            key = hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            unique.setdefault(key, query)
        return unique

    def _web_history(self, product_id: UUID, revision: str) -> dict:
        saved = self._store.get(BROAD_WEB_QUERY_NAMESPACE, str(product_id)) or {}
        if saved.get("product_revision_id") != revision:
            return {}
        cutoff = (datetime.now(UTC) - _WEB_RESULT_TTL).timestamp()
        return {
            key: row for key, row in (saved.get("queries") or {}).items() if row["checked_at"] > cutoff
        }

    async def _public_web_search(
        self, provider, query, key, history, product_id, revision, *, telegram=None, attempt=None,
    ) -> list[SearchHit]:
        cached = history.get(key)
        if cached is not None:
            hits = [SearchHit(**hit) for hit in cached["hits"]]
        else:
            hits = await provider.search(query.discovery_query, limit=_BROAD_WEB_HIT_LIMIT)
        if telegram:
            accepted = []
            for hit in hits[:_BROAD_WEB_HIT_LIMIT]:
                clean, result = evaluate_hit(hit, telegram.excluded, telegram.languages)
                if attempt is not None:
                    attempt.results.append(result)
                if clean is not None:
                    accepted.append(clean)
            hits = accepted
            if attempt is not None:
                if attempt.results:
                    attempt.outcome = "results"
                else:
                    attempt.outcome = "no_cached_hits" if cached is not None else "empty"
        if cached is not None:
            return hits
        history[key] = {"checked_at": datetime.now(UTC).timestamp(), "hits": [asdict(hit) for hit in hits]}
        # A partial scan can be interrupted. Each successful query is reusable
        # by a retry or the other research entry point as soon as it returns.
        self._store.put(BROAD_WEB_QUERY_NAMESPACE, str(product_id), {
            "product_revision_id": revision, "queries": dict(history),
        })
        return hits

    async def discover_platform_preview(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        platform: DistributionPlatform,
        *,
        attempt_scope: str | None = None,
    ) -> BroadResearchOpportunityView | None:
        """Research only the selected customer channel using real public-web evidence."""
        if not icp_result.icps:
            return None
        provider = self._search_provider or get_search_provider()
        if isinstance(provider, MockSearchProvider):
            raise PreviewResearchUnavailableError("Public-web research is not configured.")

        surface, kind, source_class, suffix, allowed_hosts = _PLATFORM_RESEARCH[platform]
        candidates = [
            self._query(surface, kind, icp, source_class, f"{self._context(product, icp)} {suffix}")
            for icp in (icp_result.icps if attempt_scope else icp_result.icps[:1])
        ]
        query = (
            self._reserve_preview_query(attempt_scope, candidates)
            if attempt_scope else candidates[0]
        )
        try:
            with openai_usage_context("selected_channel_research", product.id):
                hits = await provider.search(query.discovery_query, limit=3)
        except Exception as exc:
            raise PreviewResearchUnavailableError(
                "Selected-channel public-web research is temporarily unavailable."
            ) from exc

        matching_hits = [
            hit for hit in hits if self._host_matches(hit.url, allowed_hosts)
        ]
        if not matching_hits:
            return None
        return self._hit_opportunity(product, query, matching_hits[0])

    def _reserve_preview_query(self, scope: str, candidates: list[_ResearchQuery]) -> _ResearchQuery:
        """The starting-move lock serializes selection and reservation across clients."""
        now = datetime.now(UTC)
        history = self._store.get(PLATFORM_PREVIEW_ATTEMPTS_NAMESPACE, scope) or {}
        queries = {}
        for candidate in candidates:
            text = candidate.discovery_query.query.casefold()
            digest = hashlib.sha256(text.encode()).hexdigest()
            queries.setdefault(digest, candidate)
        # Try unsearched segments first, then the least recently attempted query.
        selected = min(queries, key=lambda digest: history.get(digest, 0))
        cooldown = _PLATFORM_QUERY_COOLDOWN.total_seconds()
        available_at = history.get(selected, 0) + cooldown
        if available_at > now.timestamp():
            raise PreviewSearchCooldown(datetime.fromtimestamp(available_at, UTC))

        # Record before the network call. A timeout may already have incurred a charge.
        history = {
            key: timestamp for key, timestamp in history.items()
            if key in queries or timestamp + cooldown > now.timestamp()
        }
        history[selected] = now.timestamp()
        self._store.put(PLATFORM_PREVIEW_ATTEMPTS_NAMESPACE, scope, history)
        return queries[selected]

    async def discover(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
    ) -> BroadResearchMapView:
        revision = assert_source_current(self._store, product)
        require_current_result(self._store, product.id, getattr(icp_result, "product_revision_id", None))
        icps = list(icp_result.icps[:2])
        queries = [query for icp in icps for query in self._queries(product, icp)]
        provider = self._search_provider or get_search_provider()
        requests = self._unique_web_queries(provider, queries, task="broad_research")
        with runtime_advisory_lock(self._store, _BROAD_WEB_RESEARCH_INFLIGHT, str(product.id)) as acquired:
            if not acquired:
                raise RuntimeError("Public-web research is already running for this product.")
            history = self._web_history(product.id, revision)
            with openai_usage_context("broad_research", product.id):
                results = await asyncio.gather(
                    *(self._public_web_search(provider, query, key, history, product.id, revision)
                      for key, query in requests.items()),
                    return_exceptions=True,
                )

        opportunities: list[BroadResearchOpportunityView] = []
        seen: set[tuple[ResearchSurface, str]] = set()
        completed_count = 0
        for query, result in zip(requests.values(), results, strict=True):
            if isinstance(result, BaseException):
                continue
            completed_count += 1
            if not result:
                continue
            hits = list(result)
            if query.surface == ResearchSurface.SEARCH:
                opportunity = self._search_cluster(product, query, hits)
                dedupe_key = (query.surface, query.discovery_query.query.casefold())
                if dedupe_key not in seen:
                    seen.add(dedupe_key)
                    opportunities.append(opportunity)
                continue
            for hit in hits:
                normalized_url = hit.url.rstrip("/").casefold()
                dedupe_key = (query.surface, normalized_url)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                opportunities.append(self._hit_opportunity(product, query, hit))

        if not opportunities and completed_count < len(requests):
            raise BroadResearchUnavailableError("Public-web research is temporarily unavailable. Try again.")
        opportunities.sort(
            key=lambda item: (-item.relevance_score, item.surface.value, item.title.casefold())
        )
        view = BroadResearchMapView(
            product_id=product.id,
            product_revision_id=assert_source_current(self._store, product),
            icp_count=len(icps),
            opportunity_count=len(opportunities),
            opportunities=opportunities,
            successful_query_count=completed_count,
        )
        self._store.put(
            BROAD_RESEARCH_NAMESPACE,
            str(product.id),
            view.model_dump(mode="json"),
        )
        return view

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(BROAD_RESEARCH_NAMESPACE)
            self._store.clear_namespace(BROAD_WEB_QUERY_NAMESPACE)

    def _queries(self, product: ProductProfileView, icp: ICPView) -> list[_ResearchQuery]:
        context = self._context(product, icp)
        return [
            self._query(
                ResearchSurface.CREATOR,
                "CREATOR_PROFILE",
                icp,
                SourceClass.CREATOR,
                f"{context} creators experts YouTube X blogs",
            ),
            self._query(
                ResearchSurface.MEDIA,
                "PUBLICATION_OR_PODCAST",
                icp,
                SourceClass.NEWSLETTER_SITE,
                f"{context} newsletter podcast publication media",
            ),
            self._query(
                ResearchSurface.PARTNERSHIP,
                "PARTNER_OR_AFFILIATE",
                icp,
                SourceClass.PARTNERSHIP,
                f"{context} partner affiliate integration marketplace",
            ),
            self._query(
                ResearchSurface.SEARCH,
                "QUERY_CLUSTER",
                icp,
                SourceClass.SEARCH,
                f"{icp.pain} {icp.desired_outcome} alternatives how to",
            ),
            self._query(
                ResearchSurface.DIRECTORY,
                "DIRECTORY_OR_REVIEW_SITE",
                icp,
                SourceClass.DIRECTORY,
                f"{context} directory reviews alternatives comparison",
            ),
            self._query(
                ResearchSurface.COMMUNITY,
                "PUBLIC_COMMUNITY",
                icp,
                SourceClass.COMMUNITY,
                f"{context} forum Discord community discussion",
            ),
        ]

    @staticmethod
    def _query(
        surface: ResearchSurface,
        kind: str,
        icp: ICPView,
        source_class: SourceClass,
        text: str,
    ) -> _ResearchQuery:
        return _ResearchQuery(
            surface=surface,
            kind=kind,
            icp=icp,
            discovery_query=DiscoveryQuery(
                source_class=source_class,
                query=" ".join(text.split())[:800],
            ),
        )

    @staticmethod
    def _context(product: ProductProfileView, icp: ICPView) -> str:
        product_context = product.problem_or_desire or product.value_proposition or product.description
        return " ".join(f"{icp.title} {product_context}".split())[:500]

    def _hit_opportunity(
        self,
        product: ProductProfileView,
        query: _ResearchQuery,
        hit: SearchHit,
    ) -> BroadResearchOpportunityView:
        status, requirement = _SURFACE_EXECUTION[query.surface]
        evidence = self._evidence(hit)
        return BroadResearchOpportunityView(
            id=self._id(product.id, query.surface, hit.url),
            product_id=product.id,
            icp_id=query.icp.id,
            surface=query.surface,
            kind=query.kind,
            title=hit.title[:500],
            url=hit.url[:2000],
            rationale=self._rationale(query.surface, query.icp),
            relevance_score=self._score(query.icp, 1),
            execution_status=status,
            execution_requirement=requirement,
            provenance=[evidence],
        )

    def _search_cluster(
        self,
        product: ProductProfileView,
        query: _ResearchQuery,
        hits: list[SearchHit],
    ) -> BroadResearchOpportunityView:
        status, requirement = _SURFACE_EXECUTION[ResearchSurface.SEARCH]
        query_text = query.discovery_query.query
        return BroadResearchOpportunityView(
            id=self._id(product.id, ResearchSurface.SEARCH, query_text),
            product_id=product.id,
            icp_id=query.icp.id,
            surface=ResearchSurface.SEARCH,
            kind=query.kind,
            title=f"Search cluster: {query.icp.pain}"[:500],
            url=None,
            rationale=(
                f"Search intent around the pain and desired outcome of {query.icp.title} "
                "can be tested as an SEO/content cluster before any paid-search integration exists."
            )[:1200],
            relevance_score=self._score(query.icp, len(hits)),
            execution_status=status,
            execution_requirement=requirement,
            provenance=[self._evidence(hit) for hit in hits],
        )

    @staticmethod
    def _evidence(hit: SearchHit) -> BroadResearchEvidenceView:
        return BroadResearchEvidenceView(
            query=hit.query[:800],
            title=hit.title[:500],
            url=hit.url[:2000],
            snippet=hit.snippet[:1200],
        )

    @staticmethod
    def _score(icp: ICPView, evidence_count: int) -> float:
        return round(
            min(100.0, 45.0 + icp.score * 0.45 + min(evidence_count, 3) * 3.0),
            1,
        )

    @staticmethod
    def _rationale(surface: ResearchSurface, icp: ICPView) -> str:
        descriptions = {
            ResearchSurface.CREATOR: (
                "A concrete creator audience may already concentrate this customer segment."
            ),
            ResearchSurface.MEDIA: (
                "A specialist media, newsletter or podcast may already aggregate this customer segment."
            ),
            ResearchSurface.PARTNERSHIP: (
                "A complementary business or affiliate surface may provide distribution "
                "through a partner relationship."
            ),
            ResearchSurface.DIRECTORY: (
                "A directory, comparison or review surface may intercept customers while "
                "they evaluate alternatives."
            ),
            ResearchSurface.COMMUNITY: (
                "A public community may contain active discussions around this segment's "
                "problem and alternatives."
            ),
        }
        return f"{descriptions[surface]} Target segment: {icp.title}."[:1200]

    @staticmethod
    def _host_matches(url: str, allowed_hosts: tuple[str, ...]) -> bool:
        try:
            host = (urlparse(url).hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        return any(host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts)

    @staticmethod
    def _id(product_id: UUID, surface: ResearchSurface, value: str) -> UUID:
        digest = hashlib.sha256(value.strip().casefold().encode("utf-8")).hexdigest()
        return uuid5(_BROAD_RESEARCH_UUID_NAMESPACE, f"{product_id}:{surface.value}:{digest}")


broad_research_service = BroadResearchService(get_runtime_store())
