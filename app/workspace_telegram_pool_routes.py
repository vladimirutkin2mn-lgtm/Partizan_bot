"""Private pilot registration. No global intake, operator, assignment or channel controls."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import Field, SecretStr, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from app.account_pool_login import PoolLoginError
from app.account_pool_routes import (
    _NO_STORE,
    IdempotencyKey,
    StartRequest,
    VerifyCodeRequest,
    VerifyPasswordRequest,
    _bounded_request,
    _failure,
    _StrictRequest,
)
from app.account_pool_store import PoolConfigurationError, PoolError
from app.account_pool_telegram import TelegramLoginError, TelegramLoginProvider
from app.config import Settings, get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    CustomerAccountService,
)
from app.customer_funnel import CustomerProjectAccessError, CustomerProjectNotFoundError
from app.runtime_store import get_runtime_store
from app.workspace_telegram_pool import WorkspaceTelegramPool
from app.workspace_telegram_pool_grant import granted_application


class AddRequest(_StrictRequest):
    phone: Annotated[SecretStr, Field(min_length=8, max_length=16)]
    idempotency_key: IdempotencyKey


def _same_origin(request: Request, settings: Settings) -> bool:
    origin = request.headers.get("origin")
    if (
        request.headers.get("x-partizan-workspace-pool") != "1"
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or (origin is not None and origin != settings.partizan_public_base_url)
        or request.query_params
    ):
        return False
    return request.method == "GET" or (
        origin is not None
        and request.headers.get("content-type", "").partition(";")[0].strip().lower() == "application/json"
    )


def _authorized(request: Request, settings: Settings) -> WorkspaceTelegramPool | Response:
    try:
        project_id = UUID(request.path_params["project_id"])
    except ValueError:
        return _failure(404, "NOT_FOUND")
    store = get_runtime_store()
    project = CustomerAccountService(store).read_project_for_session(
        session_token=request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE), project_id=project_id,
    )
    owner = UUID(project["customer_account_id"])
    application = granted_application(store, settings, owner, project_id)
    if application is None:
        return _failure(404, "NOT_FOUND")
    request.state.pool_owner = owner
    request.state.pool_project = project_id
    return WorkspaceTelegramPool(store, settings, owner, project_id, application, TelegramLoginProvider())


class WorkspacePoolRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request: Request) -> Response:
            try:
                settings = get_settings()
                if not _same_origin(request, settings):
                    return _failure(403, "REQUEST_REJECTED")
                if not request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE):
                    raise CustomerAccountAuthenticationError
                bounded = await _bounded_request(request, max_body=4096)
                if isinstance(bounded, Response):
                    return bounded
                # Check the current permission after upload and before parsing login data.
                service = await run_in_threadpool(_authorized, bounded, settings)
                if isinstance(service, Response):
                    return service
                bounded.state.workspace_pool = service
                response = await handler(bounded)
                response.headers.update(_NO_STORE)
                return response
            except CustomerAccountAuthenticationError:
                return JSONResponse({"detail": {"code": "AUTH_REQUIRED"}}, status_code=401, headers=_NO_STORE)
            except (CustomerProjectNotFoundError, CustomerProjectAccessError):
                return _failure(404, "NOT_FOUND")
            except (RequestValidationError, HTTPException):
                # FastAPI validation messages contain the raw payload, including login secrets.
                return _failure(422, "INVALID_REQUEST")
            except PoolConfigurationError:
                return _failure(503, "POOL_UNAVAILABLE")
            except (PoolError, PoolLoginError, TelegramLoginError) as exc:
                retry = getattr(exc, "retry_after", None)
                code = exc.code.upper()
                status = 404 if code == "NOT_FOUND" else 429 if retry else 409
                return _failure(status, code, retry_after=retry)
            except Exception:
                return _failure(503, "POOL_UNAVAILABLE")

        return private


router = APIRouter(
    prefix="/customer/workspace/{project_id}/telegram-pool",
    route_class=WorkspacePoolRoute, include_in_schema=False,
)


@router.get("")
def list_accounts(request: Request) -> dict:
    response = {"accounts": request.state.workspace_pool.list_accounts()}
    if request.headers.get("x-partizan-pool-allocation") == "1" or request.method == "POST":
        from app.workspace_pool_allocation import allocation_view

        try:
            response["allocation"] = allocation_view(
                get_runtime_store(), get_settings(), request.state.pool_owner, request.state.pool_project,
            )
        except Exception:
            # Registration and revocation must remain accessible if the forecast is unavailable.
            from app.workspace_pool_allocation import STATE

            response["allocation"] = {
                "enabled": bool(get_runtime_store().get(STATE, str(request.state.pool_project))),
                "draft_only": True, "status": "NEED_DATA", "reasons": ["RECHECK_REQUIRED"],
            }
    return response


class AllocationRequest(_StrictRequest):
    enabled: StrictBool


@router.post("/allocation")
def allocation(request: Request, payload: AllocationRequest) -> dict:
    from app.workspace_pool_allocation import set_allocation

    set_allocation(
        get_runtime_store(), get_settings(), request.state.pool_owner,
        request.state.pool_project, enabled=payload.enabled,
    )
    return list_accounts(request)


@router.post("/start")
async def add(request: Request, payload: AddRequest) -> dict:
    return await request.state.workspace_pool.add(payload.phone.get_secret_value(), payload.idempotency_key)


@router.post("/{intake_id}/start")
async def start(request: Request, intake_id: UUID, payload: StartRequest) -> dict:
    return await request.state.workspace_pool.start(
        intake_id, payload.expected_revision, payload.idempotency_key,
    )


@router.post("/{intake_id}/verify-code")
async def verify_code(request: Request, intake_id: UUID, payload: VerifyCodeRequest) -> dict:
    return await request.state.workspace_pool.verify_code(
        intake_id, payload.attempt_id, payload.expected_revision, payload.code.get_secret_value(),
    )


@router.post("/{intake_id}/verify-password")
async def verify_password(request: Request, intake_id: UUID, payload: VerifyPasswordRequest) -> dict:
    return await request.state.workspace_pool.verify_password(
        intake_id, payload.attempt_id, payload.expected_revision, payload.password.get_secret_value(),
    )
