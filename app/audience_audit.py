"""Read the stored segment ranking without running, updating or billing research."""

from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from app.audience_privacy import redact_audience_data
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.icp_agent import ICPCandidate, ICPEngine
from app.icp_service import ICP_NAMESPACE
from app.models import ProductProfileStatus
from app.product_intake import PRODUCT_INTAKE_NAMESPACE
from app.product_revisions import product_revision, starting_move_result_current
from app.runtime_store import RuntimeStateStore
from app.schemas import ICPGenerationResponse, ProductProfileView
from app.telegram_preview_evidence import PreviewAttempt


class _Message(BaseModel):
    role: Literal["system", "user"]
    content: str


class _Call(BaseModel):
    model: str | None = None
    reasoning_effort: str | None = None
    duration_ms: int | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    web_search_calls: int | None = None
    estimated_cost_usd: str | None = None
    pricing_version: str | None = None


class _Measurements(BaseModel):
    duration_ms: int | None = Field(default=None, ge=0)
    calls: list[_Call] = Field(default_factory=list)


class _WebMeasurements(_Measurements):
    attempts: list[PreviewAttempt] = Field(default_factory=list)


class _RedactedCandidate(ICPCandidate):
    # After replacing a link the original minimum length no longer applies.
    description: str


class _RecordedGeneration(_Measurements):
    source: Literal["MODEL", "NO_PROVIDER", "PROVIDER_ERROR"]
    created_at: datetime
    messages: list[_Message]
    candidates: list[_RedactedCandidate]


def _generation(row: dict, product: ProductProfileView, ranking: ICPGenerationResponse) -> dict:
    if recorded := row.get("generation_diagnostics"):
        trace = _RecordedGeneration.model_validate(recorded)
        return {
            **trace.model_dump(mode="json"),
            "prompt_kind": "RECORDED" if trace.messages else "UNAVAILABLE",
        }

    # Absence of a template marker does not prove the model succeeded. We
    # cannot infer the model, price, latency or the original candidate order.
    template = bool(ranking.icps) and all(
        item.rationale == ["Deterministic local fallback for contract testing."] for item in ranking.icps
    )
    engine = ICPEngine(None)
    engine.preview = row.get("preview_prompt") is True
    messages = [] if template else engine._build_messages(product.model_dump(mode="json"))
    return {
        "source": "LEGACY_TEMPLATE" if template else "UNKNOWN",
        "created_at": None, "duration_ms": None, "calls": [], "candidates": [],
        "prompt_kind": "RECONSTRUCTED" if messages else "UNAVAILABLE",
        "messages": [{"role": message.role, "content": message.content} for message in messages],
    }


def _preview(store: RuntimeStateStore, project: dict) -> dict | None:
    preview = project.get("preview") or {}
    if not starting_move_result_current(store, project, preview.get("research_product_revision_id")):
        return None
    opportunity = preview.get("free_opportunity") or {}
    evidence = opportunity.get("provenance") or []

    def text(value):
        return value if isinstance(value, str) else None

    # A saved web hit can be just an invitation, without a single readable
    # post. Expose the kind of evidence without exposing the invite token.
    target = urlsplit(text(opportunity.get("url")) or "")
    invite = (
        target.hostname in {"t.me", "telegram.me", "telegram.dog"}
        and target.path.lower().startswith(("/+", "/joinchat/", "/%2b"))
    )
    return {
        "telegram_invite": invite,
        "status": text(preview.get("free_research_status", "NOT_RUN")),
        "title": text(opportunity.get("title")),
        "rationale": text(opportunity.get("rationale")),
        "query": text(evidence[0].get("query")) if evidence else None,
        **_WebMeasurements.model_validate(preview.get("web_measurements") or {}).model_dump(),
    }


def read_audience_audit(store: RuntimeStateStore, project: dict) -> dict:
    """The caller must authenticate the operator and check the live owner grant first."""
    unavailable = {"project_id": project["id"], "status": "UNAVAILABLE"}
    empty = {**unavailable, "status": "NOT_GENERATED"}
    stale = {**unavailable, "status": "STALE"}
    product_id = project.get("product_id")
    if not product_id:
        return empty
    # Never mix evidence from projects sharing a product, or serve a cached
    # response from another process after a rescan.
    owners = store.list_namespace(CUSTOMER_PROJECT_NAMESPACE, match={"product_id": product_id})
    if len(owners) != 1 or owners[0] != project:
        return unavailable
    row = store.get(ICP_NAMESPACE, product_id)
    if row is None:
        return empty
    intake = store.get(PRODUCT_INTAKE_NAMESPACE, product_id)
    if not intake:
        return unavailable
    try:
        profile = ProductProfileView.model_validate(intake["product"])
        ranking = ICPGenerationResponse.model_validate(row)
        if (
            str(profile.id) != product_id or ranking.product_id != profile.id
            or any(item.product_id != profile.id for item in ranking.icps)
            or len(ranking.icps) != ranking.ranked_count
        ):
            return unavailable
        revision = product_revision(intake["product"])
        if (
            profile.status != ProductProfileStatus.CONFIRMED
            or project.get("understanding_confirmed") is False
            or project.get("product_revision_id") not in (None, revision)
            or profile.revision_id not in (None, revision)
            or (ranking.product_revision_id is None and profile.revision_id)
            or ranking.product_revision_id not in (None, revision)
        ):
            return stale
        data = redact_audience_data({
            "generated_count": ranking.generated_count, "ranked_count": ranking.ranked_count,
            "icps": [
                item.model_dump(mode="json", exclude={"id", "product_id"}) for item in ranking.icps
            ],
            "duplicate_clusters": [group.model_dump() for group in ranking.duplicate_clusters],
            **_generation(row, profile, ranking),
            "preview": _preview(store, project),
        })
    except (KeyError, TypeError, ValueError, AttributeError):
        return unavailable
    if (
        store.get(CUSTOMER_PROJECT_NAMESPACE, project["id"]) != project
        or store.get(PRODUCT_INTAKE_NAMESPACE, product_id) != intake
        or store.get(ICP_NAMESPACE, product_id) != row
    ):
        return stale
    return {"project_id": project["id"], "status": "READY", "revision": ranking.product_revision_id, **data}
