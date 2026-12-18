"""Opt-in operator-only, aggregate catalog preview. Never changes delivery state."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app.community_catalog import CommunityIdentity, FactAttributes
from app.community_catalog_legacy_audit import audit_legacy_coverage
from app.community_catalog_planning import CatalogRequest, plan_catalog
from app.community_targets import AccountIdentity, TargetCandidate
from app.config import get_settings
from app.operator_auth import OPERATOR_KEY_HEADER
from app.product_revisions import product_revision
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_audience_decisions import audience_fingerprint

_MAX_BODY = 96 * 1024
_HEADERS = {"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff"}


def _error(status: int, code: str) -> JSONResponse:
    headers = dict(_HEADERS)
    if status == 401:
        headers["WWW-Authenticate"] = "PartizanOperatorKey"
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=headers)


class _ScopeError(ValueError):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


class CatalogOperatorRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def sanitized(request: Request) -> Response:
            try:
                settings = get_settings()
                expected = settings.operator_api_key
                if expected is None or not expected.get_secret_value().strip():
                    return _error(503, "OPERATOR_KEY_NOT_CONFIGURED")
                key = request.headers.get(OPERATOR_KEY_HEADER, "")
                if not hmac.compare_digest(key.encode(), expected.get_secret_value().encode()):
                    return _error(401, "OPERATOR_AUTH_REQUIRED")
                if not settings.community_catalog_preview_enabled:
                    return _error(503, "CATALOG_PREVIEW_DISABLED")
                if request.method == "POST":
                    length = request.headers.get("content-length")
                    if length is not None and (not length.isdecimal() or int(length) > _MAX_BODY):
                        return _error(413, "REQUEST_TOO_LARGE")
                    body = bytearray()
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > _MAX_BODY:
                            return _error(413, "REQUEST_TOO_LARGE")
                        body.extend(chunk)

                    async def replay():
                        return {"type": "http.request", "body": bytes(body), "more_body": False}

                    request = Request(request.scope, receive=replay)
                response = await handler(request)
                response.headers.update(_HEADERS)
                return response
            except RequestValidationError:
                return _error(422, "INVALID_REQUEST")
            except _ScopeError as exc:
                return _error(exc.status, exc.code)
            except HTTPException as exc:
                return _error(exc.status_code, "REQUEST_REJECTED")
            except ValueError as exc:
                if exc.args == ("CATALOG_SNAPSHOT_CHANGED",):
                    return _error(409, "CATALOG_SNAPSHOT_CHANGED")
                return _error(422, "INVALID_EVIDENCE")
            except Exception:
                return _error(503, "CATALOG_UNAVAILABLE")

        return sanitized


router = APIRouter(prefix="/v1/operator/community-catalog", include_in_schema=False,
                   route_class=CatalogOperatorRoute)
NativeId = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
Code = Annotated[str, Field(strict=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class CatalogFilters(_Request):
    languages: Annotated[list[Code], Field(max_length=32)] = Field(default_factory=list)
    topics: Annotated[list[Code], Field(max_length=32)] = Field(default_factory=list)
    markets: Annotated[list[Code], Field(max_length=32)] = Field(default_factory=list)
    audiences: Annotated[list[Code], Field(max_length=32)] = Field(default_factory=list)


class CatalogTarget(_Request):
    peer_id: NativeId
    kind: Literal["GROUP", "CHANNEL"]
    peer_type: Literal["CHAT", "CHANNEL"]
    format: Literal["COMMENT", "DISCUSSION"]
    post_id: NativeId


class PreviewRequest(_Request):
    segment_id: UUID
    method: Code
    filters: CatalogFilters = Field(default_factory=CatalogFilters)
    native_account_ids: Annotated[list[NativeId], Field(min_length=1, max_length=2)]
    candidates: Annotated[list[CatalogTarget], Field(max_length=200)]


def _active(project: dict) -> bool:
    return (not project.get("deleted_at") and not project.get("archived_at")
            and project.get("status") not in {"ARCHIVED", "DELETED"})


def _active_product(store: RuntimeStateStore, project_id: UUID) -> str:
    project = store.get("customer_acquisition_projects", str(project_id))
    if not project or not _active(project) or str(project.get("id")) != str(project_id):
        raise _ScopeError(404, "PROJECT_NOT_FOUND")
    try:
        product_id = str(UUID(str(project["product_id"])))
    except (KeyError, ValueError):
        raise _ScopeError(409, "PROJECT_PRODUCT_REQUIRED") from None
    active = [
        row for row in store.list_namespace("customer_acquisition_projects", match={"product_id": product_id})
        if _active(row)
    ]
    if len(active) != 1 or str(active[0].get("id")) != str(project_id):
        raise _ScopeError(409, "PROJECT_PRODUCT_AMBIGUOUS")
    return product_id


def _scope(store: RuntimeStateStore, project_id: UUID, segment_id: UUID) -> tuple[str, str, str]:
    product_id = _active_product(store, project_id)
    product = (store.get("product_intake", product_id) or {}).get("product")
    if not product or str(product.get("id")) != product_id or product.get("status") != "CONFIRMED":
        raise _ScopeError(409, "PRODUCT_NOT_CONFIRMED")
    revision = product_revision(product)
    audience = store.get("icp_generation", product_id) or {}
    if audience.get("product_id") != product_id or audience.get("product_revision_id") != revision:
        raise _ScopeError(409, "AUDIENCE_REVISION_STALE")
    segments = [row for row in audience.get("icps", []) if row.get("id") == str(segment_id)]
    if len(segments) != 1 or segments[0].get("product_id") != product_id:
        raise _ScopeError(409, "SEGMENT_NOT_CURRENT")
    segment_revision = audience_fingerprint(segments)
    if segment_revision is None:
        raise _ScopeError(409, "SEGMENT_NOT_CURRENT")
    return product_id, revision, segment_revision


@router.get("/{project_id}/coverage")
def coverage(
    project_id: UUID, compare_schedule_days: Annotated[int | None, Query(ge=1, le=366)] = None,
) -> dict:
    store = get_runtime_store()
    product_id = _active_product(store, project_id)
    result = audit_legacy_coverage(
        store, project_id=project_id, now=datetime.now(UTC), compare_schedule_days=compare_schedule_days,
    )
    if _active_product(store, project_id) != product_id:
        raise _ScopeError(409, "PROJECT_SCOPE_CHANGED")
    return result


@router.post("/{project_id}/preview")
def preview(project_id: UUID, payload: PreviewRequest) -> dict:
    store = get_runtime_store()
    scope = _scope(store, project_id, payload.segment_id)
    product_id, revision, segment_revision = scope
    request = CatalogRequest(
        project_id=str(project_id), product_id=product_id, product_revision=revision,
        segment_id=str(payload.segment_id), segment_revision=segment_revision,
        method=payload.method, filters=FactAttributes(**payload.filters.model_dump()),
        profiles=tuple(AccountIdentity(i) for i in payload.native_account_ids),
        candidates=tuple(
            TargetCandidate(CommunityIdentity(c.peer_id, c.kind, c.peer_type), c.format, c.post_id)
            for c in payload.candidates
        ),
    )
    result = plan_catalog(store, request, now=datetime.now(UTC)).summary()
    if _scope(store, project_id, payload.segment_id) != scope:
        raise _ScopeError(409, "PROJECT_SCOPE_CHANGED")
    return result
