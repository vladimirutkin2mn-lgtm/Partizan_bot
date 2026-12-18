"""Explicitly scoped operator-only P9b diagnostics, disabled by default."""

import hmac
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app.config import get_settings
from app.operator_auth import OPERATOR_KEY_HEADER
from app.project_growth_result_source import ResultSourceError, SourceWindow, read_growth_result_source
from app.runtime_store import get_runtime_store

_HEADERS = {"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}


def _error(status, code):
    headers = dict(_HEADERS)
    if status == 401:
        headers["WWW-Authenticate"] = "PartizanOperatorKey"
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=headers)


class ResultSourceRoute(APIRoute):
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
                if not settings.growth_result_source_preview_enabled:
                    return _error(503, "RESULT_SOURCE_PREVIEW_DISABLED")
                if settings.growth_result_source_project_id is None:
                    return _error(503, "RESULT_SOURCE_SCOPE_NOT_CONFIGURED")
                # Do not inspect or read a different customer's events even
                # if the operator is authenticated. Scope is server-config only.
                try:
                    project_id = UUID(request.path_params.get("project_id", ""))
                except (ValueError, TypeError, AttributeError):
                    return _error(422, "INVALID_REQUEST")
                if project_id != settings.growth_result_source_project_id:
                    return _error(404, "PROJECT_NOT_FOUND")
                response = await handler(request)
                response.headers.update(_HEADERS)
                return response
            except RequestValidationError:
                return _error(422, "INVALID_REQUEST")
            except ResultSourceError as exc:
                code = exc.args[0] if exc.args else ""
                if code == "PROJECT_NOT_FOUND":
                    return _error(404, code)
                if code in {
                    "SOURCE_SNAPSHOT_CHANGED",
                    "SOURCE_LIMIT_EXCEEDED",
                    "PRODUCT_SCOPE_REQUIRED",
                    "EVENT_IDENTITY_CONFLICT",
                }:
                    return _error(409, code)
                if code == "INVALID_WINDOW":
                    return _error(422, code)
                return _error(503, "RESULT_SOURCE_UNAVAILABLE")
            except HTTPException as exc:
                return _error(exc.status_code, "REQUEST_REJECTED")
            except Exception:
                return _error(503, "RESULT_SOURCE_UNAVAILABLE")

        return sanitized


router = APIRouter(
    prefix="/v1/operator/growth-result-source", include_in_schema=False, route_class=ResultSourceRoute
)


class PreviewQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    start: AwareDatetime
    end: AwareDatetime
    attribution_days: Annotated[int, Field(ge=1, le=90)]


@router.get("/{project_id}/preview")
def preview(project_id: UUID, query: Annotated[PreviewQuery, Query()]) -> dict:
    return read_growth_result_source(
        get_runtime_store(),
        project_id,
        SourceWindow(query.start, query.end, query.attribution_days),
        now=datetime.now(UTC),
    )
