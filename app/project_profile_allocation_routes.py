"""P5 operator preview: never reserves profiles, work, money or external actions."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app.community_catalog import CommunityIdentity
from app.community_targets import TargetCandidate
from app.config import get_settings
from app.operator_auth import OPERATOR_KEY_HEADER
from app.project_profile_allocation import preview_profile_allocation
from app.project_profile_strategy import StrategyConflict, StrategyError, StrategyRequirement
from app.runtime_store import get_runtime_store

_MAX_BODY = 96 * 1024
_HEADERS = {"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff"}


def _error(status: int, code: str) -> JSONResponse:
    headers = dict(_HEADERS)
    if status == 401:
        headers["WWW-Authenticate"] = "PartizanOperatorKey"
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=headers)


class AllocationOperatorRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def sanitized(request: Request) -> Response:
            try:
                settings = get_settings()
                expected = settings.operator_api_key
                if expected is None or not expected.get_secret_value().strip():
                    return _error(503, "OPERATOR_KEY_NOT_CONFIGURED")
                supplied = request.headers.get(OPERATOR_KEY_HEADER, "")
                if not hmac.compare_digest(supplied.encode(), expected.get_secret_value().encode()):
                    return _error(401, "OPERATOR_AUTH_REQUIRED")
                if not settings.profile_allocation_preview_enabled:
                    return _error(503, "ALLOCATION_PREVIEW_DISABLED")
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

                response = await handler(Request(request.scope, receive=replay))
                response.headers.update(_HEADERS)
                return response
            except RequestValidationError:
                return _error(422, "INVALID_REQUEST")
            except HTTPException as exc:
                return _error(exc.status_code, "REQUEST_REJECTED")
            except StrategyConflict:
                return _error(409, "GROWTH_PLAN_OR_STRATEGY_CHANGED")
            except StrategyError as exc:
                if exc.args == ("PROJECT_NOT_CURRENT",):
                    return _error(404, "PROJECT_NOT_FOUND")
                if exc.args in (
                    ("PRODUCT_SCOPE_AMBIGUOUS",), ("PRODUCT_NOT_CONFIRMED",),
                    ("SEGMENT_NOT_CURRENT",), ("GROWTH_PLAN_REQUIRED",),
                ):
                    return _error(409, "CURRENT_PLAN_SCOPE_REQUIRED")
                return _error(422, "INVALID_EVIDENCE")
            except ValidationError:
                return _error(503, "ALLOCATION_RESPONSE_INVALID")
            except ValueError as exc:
                if exc.args in (("ALLOCATION_SNAPSHOT_CHANGED",), ("CATALOG_SNAPSHOT_CHANGED",)):
                    return _error(409, "ALLOCATION_SNAPSHOT_CHANGED")
                return _error(422, "INVALID_EVIDENCE")
            except Exception:
                return _error(503, "ALLOCATION_UNAVAILABLE")

        return sanitized


router = APIRouter(prefix="/v1/operator/profile-allocation", include_in_schema=False,
                   route_class=AllocationOperatorRoute)
NativeId = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
Revision = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
Code = Annotated[str, Field(strict=True, min_length=1, max_length=24, pattern=r"^[A-Za-z0-9_-]+$")]
Format = Literal["COMMENT", "DISCUSSION"]
ResultCode = Annotated[str, Field(strict=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Count = Annotated[int, Field(strict=True, ge=0, lt=2**63)]
Money = Annotated[str, Field(strict=True, max_length=80, pattern=r"^-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?$")]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class TargetInput(_Request):
    peer_id: NativeId
    kind: Literal["GROUP", "CHANNEL"]
    peer_type: Literal["CHAT", "CHANNEL"]
    format: Format
    post_id: NativeId


class PreviewRequest(_Request):
    expected_plan_revision: Revision
    segment_id: UUID
    language: Code
    market: Code
    formats: Annotated[list[Format], Field(min_length=1, max_length=2)]
    candidates: Annotated[list[TargetInput], Field(max_length=200)]


class _Option(_Request):
    profiles: Count
    capacity: Count
    max_capacity: Count
    planned_actions: Count | None
    scheduled_actions: Count
    expected_customers: Money | None
    spend_usd: Money | None
    incremental_customers: Money | None
    incremental_spend_usd: Money | None
    incremental_cac_usd: Money | None
    goal_gap: Money | None
    unspent_usd: Money | None
    feasible: bool
    reasons: list[ResultCode]


class _PreviewResponse(_Request):
    status: ResultCode
    plan_revision: Revision
    ready_profiles: Count
    compatible_profiles: Count
    options: Annotated[list[_Option], Field(max_length=4)]
    schedule_is_hypothetical: Literal[True] | None = None
    quota_policy: Literal["shared_linked_peers_conservative_min"] | None = None
    selected: None = None
    selected_profiles: Count | None = None
    required_actions: Count | None = None
    minimum_profiles: Count | None = None
    required_budget_usd: Money | None = None
    exclusions: dict[ResultCode, Count] | None = None
    reasons: list[ResultCode] | None = None
    strategy_revision: Revision | None = None
    snapshot_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    verified_horizon_end: datetime | None = None
    quote_status: ResultCode | None = None
    evaluated: Literal[0]
    paid_searches: Literal[0]
    execution_authorized: Literal[False]
    allocation_authorized: Literal[False]


@router.post("/{project_id}/preview")
def preview(project_id: UUID, payload: PreviewRequest) -> dict:
    result = preview_profile_allocation(
        get_runtime_store(), get_settings(),
        project_id=project_id, expected_plan_revision=payload.expected_plan_revision,
        segment_id=payload.segment_id,
        requirement=StrategyRequirement(payload.language, payload.market, tuple(payload.formats)),
        candidates=tuple(
            TargetCandidate(CommunityIdentity(c.peer_id, c.kind, c.peer_type), c.format, c.post_id)
            for c in payload.candidates
        ),
        now=datetime.now(UTC),
    )
    # No identities, provider errors, credentials, raw strategy or targets
    # can cross this explicit allowlisted aggregate boundary.
    return _PreviewResponse.model_validate(result).model_dump(mode="json", exclude_unset=True)
