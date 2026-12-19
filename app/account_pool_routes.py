"""Closed, opt-in operator API for P3 intake and individual Telegram authorization."""

from __future__ import annotations

import hmac
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.responses import JSONResponse, Response

from app.account_pool_login import PoolLoginError, PoolLoginService
from app.account_pool_store import PoolConfigurationError, PoolError, PoolStore
from app.account_pool_telegram import TelegramLoginError, TelegramLoginProvider, parse_telegram_applications
from app.config import Settings, get_settings
from app.operator_auth import OPERATOR_KEY_HEADER
from app.runtime_store import get_runtime_store

_NO_STORE = {
    "Cache-Control": "no-store, max-age=0",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
}
# Bound request size before schema validation, including requests without Content-Length.
_MAX_BODY = 256 * 1024


def _failure(status: int, code: str, *, retry_after: int | None = None) -> JSONResponse:
    if not re.fullmatch(r"[A-Za-z0-9_]{1,80}", code):
        code = "POOL_UNAVAILABLE"
    detail: dict[str, object] = {"code": code}
    headers = dict(_NO_STORE)
    if status == 401:
        headers["WWW-Authenticate"] = "PartizanOperatorKey"
    if type(retry_after) is int and retry_after >= 0:
        detail["retry_after"] = retry_after
        headers["Retry-After"] = str(retry_after)
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def _authorize(request: Request, settings: Settings) -> Response | None:
    # Legacy operator auth intentionally allows dev mode without a key. This
    # API never does: even read-only phone masks require an operator key.
    configured = settings.operator_api_key
    expected = configured.get_secret_value() if configured is not None else ""
    if not expected.strip():
        return _failure(503, "OPERATOR_KEY_NOT_CONFIGURED")
    provided = request.headers.get(OPERATOR_KEY_HEADER, "")
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return _failure(401, "OPERATOR_AUTH_REQUIRED")
    if not settings.account_pool_enabled:
        return _failure(503, "POOL_DISABLED")
    return None


async def _bounded_request(request: Request, *, max_body: int = _MAX_BODY) -> Request | Response:
    if request.method != "POST":
        return request
    content_length = request.headers.get("content-length")
    if content_length is not None and (not content_length.isdecimal() or int(content_length) > max_body):
        return _failure(413, "REQUEST_TOO_LARGE")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_body:
            return _failure(413, "REQUEST_TOO_LARGE")
        body.extend(chunk)
    message = {"type": "http.request", "body": bytes(body), "more_body": False}

    async def replay():
        return message

    return Request(request.scope, receive=replay)


class PoolOperatorRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def sanitized(request: Request) -> Response:
            try:
                # Verify before parsing the request or accessing the store.
                settings = get_settings()
                denied = _authorize(request, settings)
                if denied is not None:
                    return denied
                request.state.account_pool_settings = settings
                bounded = await _bounded_request(request)
                if isinstance(bounded, Response):
                    return bounded
                response = await handler(bounded)
                response.headers.update(_NO_STORE)
                return response
            except RequestValidationError:
                # FastAPI validation bodies include raw input by default,
                # including login codes/passwords and phone CSV content.
                return _failure(422, "INVALID_REQUEST")
            except HTTPException as exc:
                return _failure(
                    exc.status_code,
                    "OPERATOR_AUTH_REQUIRED" if exc.status_code == 401 else "POOL_REQUEST_REJECTED",
                )
            except PoolConfigurationError:
                return _failure(503, "POOL_CONFIGURATION_REQUIRED")
            except (PoolError, PoolLoginError, TelegramLoginError) as exc:
                code = exc.code
                retry_after = getattr(exc, "retry_after", None)
                status = 429 if retry_after else 409
                if str(code).upper() == "NOT_FOUND":
                    status = 404
                if str(code).upper() in {"APPLICATION_INVALID", "APPLICATION_CONFIGURATION_REQUIRED"}:
                    status = 503
                return _failure(status, code, retry_after=retry_after)
            except Exception:
                # Never include provider exceptions, request objects, raw body,
                # or secret-bearing stack frames in the HTTP response/logs.
                return _failure(503, "POOL_UNAVAILABLE")

        return sanitized


router = APIRouter(
    prefix="/v1/operator/pool",
    route_class=PoolOperatorRoute,
    include_in_schema=False,
    tags=["operator-account-pool"],
)
AppName = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Revision = Annotated[int, Field(strict=True, ge=0, lt=2**63 - 1)]
IdempotencyKey = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ImportPreview(_StrictRequest):
    text: Annotated[SecretStr, Field(min_length=1, max_length=96_000)]
    application: AppName
    role: Literal["SEARCH", "PUBLISH"]


class ImportConfirm(ImportPreview):
    preview_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    idempotency_key: IdempotencyKey


class RecheckRequest(_StrictRequest):
    expected_revision: Revision


class StartRequest(RecheckRequest):
    idempotency_key: IdempotencyKey


class VerifyCodeRequest(RecheckRequest):
    attempt_id: UUID
    code: Annotated[SecretStr, Field(min_length=1, max_length=16)]


class VerifyPasswordRequest(RecheckRequest):
    attempt_id: UUID
    password: Annotated[SecretStr, Field(min_length=1, max_length=256)]


def _settings(request: Request) -> Settings:
    return request.state.account_pool_settings


def _applications(request: Request):
    return parse_telegram_applications(_settings(request).account_pool_telegram_applications)


def _store(request: Request) -> PoolStore:
    return PoolStore(get_runtime_store(), _settings(request))


def _application(request: Request, payload: ImportPreview):
    app = _applications(request).get(payload.application)
    if app is None or payload.role not in app.roles:
        raise PoolLoginError("APPLICATION_NOT_CONFIGURED_FOR_ROLE")
    return app


def _login(request: Request) -> PoolLoginService:
    return PoolLoginService(_store(request), TelegramLoginProvider(), _applications(request))


def _live_disabled(request: Request) -> Response | None:
    if not _settings(request).account_pool_live_login_enabled:
        return _failure(503, "LIVE_LOGIN_DISABLED")
    return None


@router.get("")
def get_pool(request: Request) -> dict:
    applications = _applications(request)
    store = _store(request)
    return {
        "applications": [
            {"name": name, "roles": sorted(app.roles)} for name, app in sorted(applications.items())
        ],
        "intakes": store.list_intakes(applications),
        "accounts": store.list_accounts(applications),
        "live_login_enabled": _settings(request).account_pool_live_login_enabled,
    }


@router.post("/import/preview")
def preview_import(request: Request, payload: ImportPreview) -> dict:
    app = _application(request, payload)
    return _store(request).import_preview(
        payload.text.get_secret_value(), payload.application, payload.role, application_revision=app.revision
    )


@router.post("/import")
def confirm_import(request: Request, payload: ImportConfirm) -> dict:
    app = _application(request, payload)
    return _store(request).import_confirm(
        payload.text.get_secret_value(),
        payload.application,
        payload.role,
        payload.preview_hash,
        payload.idempotency_key,
        application_revision=app.revision,
    )


@router.post("/intakes/{intake_id}/start", response_model=None)
async def start_login(request: Request, intake_id: UUID, payload: StartRequest):
    disabled = _live_disabled(request)
    if disabled is not None:
        return disabled
    return await _login(request).start(str(intake_id), payload.expected_revision, payload.idempotency_key)


@router.post("/intakes/{intake_id}/verify-code", response_model=None)
async def verify_code(request: Request, intake_id: UUID, payload: VerifyCodeRequest):
    disabled = _live_disabled(request)
    if disabled is not None:
        return disabled
    return await _login(request).verify_code(
        str(intake_id),
        str(payload.attempt_id),
        payload.expected_revision,
        payload.code.get_secret_value(),
    )


@router.post("/intakes/{intake_id}/verify-password", response_model=None)
async def verify_password(request: Request, intake_id: UUID, payload: VerifyPasswordRequest):
    disabled = _live_disabled(request)
    if disabled is not None:
        return disabled
    return await _login(request).verify_password(
        str(intake_id),
        str(payload.attempt_id),
        payload.expected_revision,
        payload.password.get_secret_value(),
    )


@router.post("/sessions/{session_id}/recheck", response_model=None)
async def recheck(request: Request, session_id: UUID, payload: RecheckRequest):
    disabled = _live_disabled(request)
    if disabled is not None:
        return disabled
    return await _login(request).recheck(str(session_id), payload.expected_revision)
