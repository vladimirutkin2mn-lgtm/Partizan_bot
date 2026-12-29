from __future__ import annotations

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID

import stripe
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse

from app import workspace_llm_cost_pilot as pilot
from app.audience_audit import read_audience_audit
from app.audience_intelligence_service import audience_intelligence_service
from app.audience_privacy import audience_operator
from app.broad_research import BroadResearchUnavailableError
from app.config import Settings, get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CUSTOMER_ACCOUNT_SESSION_DAYS,
    CustomerAccountAuthenticationError,
    CustomerAccountConflictError,
    customer_account_service,
)
from app.customer_account_schemas import (
    CustomerAccountClaimProjectRequest,
    CustomerAccountLoginRequest,
    CustomerAccountRegisterRequest,
    CustomerAccountView,
    CustomerWorkspaceView,
)
from app.customer_autopilot import customer_autopilot_service
from app.customer_billing import (
    BillingConfigurationError,
    create_growth_balance_checkout,
    expire_checkout,
    retrieve_launch_checkout,
    usd_to_cents,
)
from app.customer_funnel import (
    CustomerPaymentRequiredError,
    CustomerProjectAccessError,
    CustomerProjectNotFoundError,
    customer_funnel_service,
)
from app.customer_growth_results import customer_growth_results_service
from app.customer_meta_oauth import CustomerMetaOAuthError, customer_meta_oauth_service
from app.customer_performance import customer_performance_service
from app.customer_schemas import (
    CheckoutResponse,
    CustomerAutopilotConfigureRequest,
    CustomerAutopilotOverview,
    CustomerAutopilotStatusRequest,
    CustomerClarificationAnswerRequest,
    CustomerDirectionView,
    CustomerFreeOpportunityView,
    CustomerGrowthBalanceTopUpRequest,
    CustomerGrowthBalanceVerifyRequest,
    CustomerGrowthBalanceView,
    CustomerLaunchLimitRequest,
    CustomerMetaConnectionRequest,
    CustomerMetaConnectResponse,
    CustomerMetaOptionsView,
    CustomerPreviewConfirmationResponse,
    CustomerResearchResponse,
)
from app.growth_balance import growth_balance_service
from app.preview_progress import preview_status
from app.runtime_store import get_runtime_store
from app.self_dogfood import self_dogfood_service
from app.stripe_objects import stripe_field
from app.telegram_shadow_report import _STYLE, render_html
from app.workspace_llm_costs import (
    WorkspaceLlmCostsView,
    workspace_llm_costs,
    workspace_llm_costs_enabled,
)
from app.workspace_telegram_pool_grant import pool_available

router = APIRouter(tags=["customer-account"])


def _session_cookie(
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> str | None:
    return session_token


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=CUSTOMER_ACCOUNT_SESSION_COOKIE,
        value=token,
        max_age=CUSTOMER_ACCOUNT_SESSION_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=settings.app_env.strip().lower() in {"prod", "production"},
        samesite="lax",
        path="/",
    )


def _account_error(exc: Exception) -> HTTPException:
    if isinstance(exc, BroadResearchUnavailableError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, CustomerAccountAuthenticationError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(exc, CustomerAccountConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, CustomerProjectNotFoundError):
        return HTTPException(status_code=404, detail="Customer project not found")
    if isinstance(exc, CustomerProjectAccessError):
        return HTTPException(status_code=403, detail="This project does not belong to this account")
    if isinstance(exc, CustomerPaymentRequiredError):
        return HTTPException(
            status_code=402,
            detail=(
                "The full market map is a separate research upgrade. "
                "Your free researched opportunity remains available; add acquisition money "
                "only for a concrete paid move."
            ),
        )
    return HTTPException(status_code=409, detail=str(exc))


def _project_access(session_token: str | None, project_id: UUID) -> tuple[CustomerAccountView, str]:
    try:
        return customer_account_service.project_access(
            session_token=session_token,
            project_id=project_id,
        )
    except (
        CustomerAccountAuthenticationError,
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
    ) as exc:
        raise _account_error(exc) from exc


@router.post("/customer/account/register", response_model=CustomerAccountView)
def register_customer_account(
    payload: CustomerAccountRegisterRequest,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerAccountView:
    try:
        account, session_token = customer_account_service.register(
            email=payload.email,
            password=payload.password,
            project_id=payload.project_id,
            customer_token=payload.customer_token,
        )
    except (
        CustomerAccountConflictError,
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
    ) as exc:
        raise _account_error(exc) from exc
    _set_session_cookie(response, session_token, settings)
    self_dogfood_service.record_project_event_best_effort(
        payload.project_id,
        event_type="SIGNUP",
        business_key=f"account:{account.account_id}",
        settings=settings,
    )
    return account


@router.post("/customer/account/login", response_model=CustomerAccountView)
def login_customer_account(
    payload: CustomerAccountLoginRequest,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerAccountView:
    try:
        account, session_token = customer_account_service.login(
            email=payload.email,
            password=payload.password,
        )
    except CustomerAccountAuthenticationError as exc:
        raise _account_error(exc) from exc
    _set_session_cookie(response, session_token, settings)
    return account


@router.post("/customer/account/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout_customer_account(
    response: Response,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> Response:
    customer_account_service.logout(session_token)
    response.delete_cookie(CUSTOMER_ACCOUNT_SESSION_COOKIE, path="/")
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/customer/account/me", response_model=CustomerAccountView)
def current_customer_account(
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerAccountView:
    try:
        return customer_account_service.view_for_session(session_token)
    except CustomerAccountAuthenticationError as exc:
        raise _account_error(exc) from exc


@router.post("/customer/account/projects/claim", response_model=CustomerAccountView)
def claim_customer_project(
    payload: CustomerAccountClaimProjectRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerAccountView:
    try:
        return customer_account_service.claim_project(
            session_token=session_token,
            project_id=payload.project_id,
            customer_token=payload.customer_token,
        )
    except (
        CustomerAccountAuthenticationError,
        CustomerAccountConflictError,
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
    ) as exc:
        raise _account_error(exc) from exc


@router.get("/customer/workspace/{project_id}", response_model=CustomerWorkspaceView)
def get_customer_workspace(
    project_id: UUID,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerWorkspaceView:
    account, customer_token = _project_access(session_token, project_id)
    # A run may finish while the workspace is assembled. Keep polling if it
    # was active when we read the project, even if that snapshot is now stale.
    stage = preview_status(get_runtime_store(), project_id)["stage"]
    try:
        project_payload = customer_funnel_service.get_project_payload(project_id, customer_token)
        project = customer_funnel_service.get_project(project_id, customer_token)
        research_clarifications = customer_funnel_service.current_research_clarifications(
            project_id,
            customer_token,
        )
        research_diagnostics: dict = {}
        product_id_raw = project_payload.get("product_id")
        if product_id_raw:
            try:
                audience_map = audience_intelligence_service.get(UUID(str(product_id_raw)))
            except (KeyError, TypeError, ValueError):
                pass
            else:
                research_diagnostics = dict(audience_map.diagnostics)
        autopilot = customer_autopilot_service.overview(project_id, customer_token)
        if autopilot.meta.connected and not autopilot.meta.ad_account_name:
            autopilot.meta.ad_account_name = customer_meta_oauth_service.resolve_ad_account_name(
                project_id,
                customer_token,
            )
    except (CustomerProjectNotFoundError, CustomerProjectAccessError, ValueError) as exc:
        raise _account_error(exc) from exc
    target_max_cac_raw = project_payload.get("autopilot_target_max_cac")
    self_dogfood_service.record_project_event_best_effort(
        project_id,
        event_type="ACTIVATED",
        business_key="first-authenticated-workspace",
        settings=settings,
    )
    preview_payload = project_payload.get("preview") or {}
    preview_directions = [
        CustomerDirectionView.model_validate(item)
        for item in preview_payload.get("directions", [])
        if isinstance(item, dict)
    ]
    preview_opportunity_payload = preview_payload.get("free_opportunity")
    preview_opportunity = (
        CustomerFreeOpportunityView.model_validate(preview_opportunity_payload)
        if isinstance(preview_opportunity_payload, dict)
        else None
    )
    return CustomerWorkspaceView(
        account=account,
        project=project,
        autopilot=autopilot,
        growth_results=customer_growth_results_service.for_product(autopilot.product_id),
        performance=customer_performance_service.for_project(
            project_id, project.product_id, autopilot.growth_balance.model_dump(),
        ),
        audience_audit_available=audience_operator(settings, account.account_id),
        llm_costs_available=(
            workspace_llm_costs_enabled(project_id, settings)
            and account.account_id == settings.workspace_llm_cost_operator_account_id
        ),
        telegram_pool_available=pool_available(settings, account.account_id, project_id),
        preview_directions=preview_directions,
        preview_stage=stage,
        preview_product_revision_id=preview_payload.get("research_product_revision_id"),
        preview_research_status=str(preview_payload.get("free_research_status") or "NOT_RUN"),
        preview_research_message=str(preview_payload.get("free_research_message") or ""),
        preview_opportunity=preview_opportunity,
        research_clarifications=research_clarifications,
        research_diagnostics=research_diagnostics,
        target_max_cac=float(target_max_cac_raw) if target_max_cac_raw is not None else None,
        autonomous_spend_confirmed=bool(project_payload.get("autopilot_spend_confirmed")),
    )


@router.get("/customer/workspace/{project_id}/preview-status")
def get_preview_status(
    project_id: UUID,
    response: Response,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> dict:
    try:
        project = customer_account_service.read_project_for_session(
            session_token=session_token, project_id=project_id,
        )
    except (
        CustomerAccountAuthenticationError, CustomerProjectNotFoundError, CustomerProjectAccessError,
    ) as exc:
        raise _account_error(exc) from exc
    if project.get("archived_at"):
        raise HTTPException(status_code=404, detail="Customer project not found")
    response.headers["Cache-Control"] = "private, no-store"
    return preview_status(get_runtime_store(), project_id)


@router.get("/customer/workspace/{project_id}/audience-audit")
def get_audience_audit(
    project_id: UUID,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> dict:
    try:
        project = customer_account_service.read_project_for_session(
            session_token=session_token, project_id=project_id,
        )
    except (
        CustomerAccountAuthenticationError, CustomerProjectNotFoundError, CustomerProjectAccessError,
    ) as exc:
        raise _account_error(exc) from exc
    if not audience_operator(settings, project["customer_account_id"]) or project.get("archived_at"):
        raise HTTPException(status_code=404, detail="Audience diagnostics unavailable")
    response.headers["Cache-Control"] = "private, no-store"
    return read_audience_audit(get_runtime_store(), project)


@router.get(
    "/customer/workspace/{project_id}/telegram-search-observation",
    response_class=HTMLResponse,
    include_in_schema=False,
)
def get_telegram_search_observation(
    project_id: UUID,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> HTMLResponse:
    """Private saved evidence only. Never assemble a workspace or refresh a search."""
    from app.telegram_search_shadow import private_observation_report

    style_hash = b64encode(sha256(_STYLE.encode()).digest()).decode()
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'sha256-{style_hash}'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex, nofollow",
    }
    denied = HTMLResponse("Отчёт недоступен.", status_code=404, headers=headers)
    owner = settings.workspace_llm_cost_operator_account_id
    if (not owner or project_id != settings.workspace_llm_cost_project_id
            or str(project_id) != pilot._PROJECT_ID):
        return denied
    store = get_runtime_store()

    def authorized():
        project = customer_account_service.read_project_for_session(
            session_token=session_token, project_id=project_id,
        )
        return (
            project.get("customer_account_id") == str(owner)
            and project.get("product_id") == pilot._PRODUCT_ID
            and not project.get("archived_at") and not project.get("autopilot_pause_reason")
            and project.get("status") not in {"ARCHIVED", "DELETED", "PAUSED", "INACTIVE"}
            and pilot.resolve_pilot_owner(store) == owner
        )

    try:
        if not authorized():
            return denied
        data = private_observation_report(store, now=datetime.now(UTC))
        if not data or data.get("status") not in {"OK", "EMPTY", "FINISHED", "STOPPED", "OTHER_RELEASE"}:
            return denied
        page = render_html(data)
        # Ownership or session access may have changed while reading the journal.
        return HTMLResponse(page, headers=headers) if authorized() else denied
    except CustomerAccountAuthenticationError:
        return HTMLResponse("Войдите в Partizan.", status_code=401, headers=headers)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError, KeyError, TypeError, ValueError):
        return denied


@router.get("/customer/workspace/{project_id}/llm-costs", response_model=WorkspaceLlmCostsView)
def get_workspace_llm_costs(
    project_id: UUID,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> WorkspaceLlmCostsView:
    account, _ = _project_access(session_token, project_id)
    if (
        not workspace_llm_costs_enabled(project_id, settings)
        or account.account_id != settings.workspace_llm_cost_operator_account_id
    ):
        raise HTTPException(status_code=404, detail="LLM costs are not available for this workspace")
    response.headers["Cache-Control"] = "private, no-store"
    return workspace_llm_costs(project_id)


@router.put("/customer/workspace/{project_id}/spending-limit", response_model=CustomerGrowthBalanceView)
def set_workspace_launch_limit(
    project_id: UUID,
    payload: CustomerLaunchLimitRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerGrowthBalanceView:
    _project_access(session_token, project_id)
    if not payload.confirm_limit:
        raise HTTPException(status_code=409, detail="Confirm the total spending limit for this project.")
    try:
        updated = growth_balance_service.set_launch_limit(
            project_id, limit_usd=payload.limit_usd, previous_limit_usd=payload.previous_limit_usd
        )
        return CustomerGrowthBalanceView.model_validate(updated, from_attributes=True)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError, ValueError, RuntimeError) as exc:
        raise _account_error(exc) from exc


@router.put(
    "/customer/workspace/{project_id}/autopilot",
    response_model=CustomerAutopilotOverview,
)
def configure_customer_workspace_autopilot(
    project_id: UUID,
    payload: CustomerAutopilotConfigureRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerAutopilotOverview:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return customer_autopilot_service.configure(project_id, customer_token, payload)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError, ValueError, RuntimeError) as exc:
        raise _account_error(exc) from exc


@router.post(
    "/customer/workspace/{project_id}/autopilot/status",
    response_model=CustomerAutopilotOverview,
)
def set_customer_workspace_autopilot_status(
    project_id: UUID,
    payload: CustomerAutopilotStatusRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerAutopilotOverview:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return customer_autopilot_service.set_status(project_id, customer_token, payload.status)
    except (
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
        CustomerPaymentRequiredError,
        ValueError,
    ) as exc:
        raise _account_error(exc) from exc


@router.post(
    "/customer/workspace/{project_id}/growth-balance/checkout",
    response_model=CheckoutResponse,
)
def create_workspace_growth_balance_checkout(
    project_id: UUID,
    payload: CustomerGrowthBalanceTopUpRequest,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CheckoutResponse:
    _, customer_token = _project_access(session_token, project_id)
    try:
        requested_amount_cents = usd_to_cents(payload.amount_usd)
        pending = growth_balance_service.active_pending_checkout(project_id)
        if pending is not None:
            session_id = str(pending["session_id"])
            existing = retrieve_launch_checkout(settings=settings, session_id=session_id)
            checkout_status = str(stripe_field(existing, "status", "") or "").lower()
            payment_status = str(
                stripe_field(existing, "payment_status", "") or ""
            ).lower()
            checkout_url = str(stripe_field(existing, "url", "") or "")
            pending_amount_cents = int(pending.get("amount_cents") or 0)
            stripe_amount_cents = int(
                stripe_field(existing, "amount_total", pending_amount_cents) or 0
            )
            same_amount = (
                pending_amount_cents == requested_amount_cents
                and stripe_amount_cents == requested_amount_cents
            )
            if checkout_status == "open" and same_amount and checkout_url:
                return CheckoutResponse(checkout_url=checkout_url)
            if checkout_status == "open" and not same_amount:
                expire_checkout(settings=settings, session_id=session_id)
                growth_balance_service.close_pending_checkout(
                    project_id,
                    session_id=session_id,
                    state="EXPIRED",
                )
            elif checkout_status == "expired":
                growth_balance_service.close_pending_checkout(
                    project_id,
                    session_id=session_id,
                    state="EXPIRED",
                )
            elif payment_status == "paid" or checkout_status == "complete":
                raise ValueError(
                    "The previous Growth Balance payment is completing; refresh the workspace shortly"
                )
            else:
                raise ValueError(
                    "The previous Growth Balance checkout is finishing; refresh the workspace shortly"
                )

        generation, stripe_customer_id, amount_cents = growth_balance_service.prepare_checkout(
            project_id,
            customer_token,
            payload.amount_usd,
        )
        public_origin = settings.partizan_public_base_url or str(request.base_url).rstrip("/")
        checkout = create_growth_balance_checkout(
            settings=settings,
            project_id=project_id,
            public_origin=public_origin,
            checkout_generation=generation,
            amount_cents=amount_cents,
            stripe_customer_id=stripe_customer_id,
            return_path="/workspace",
        )
        growth_balance_service.mark_checkout_pending(
            project_id,
            customer_token,
            session_id=checkout.session_id,
            amount_cents=amount_cents,
        )
        return CheckoutResponse(checkout_url=checkout.url)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError, ValueError) as exc:
        raise _account_error(exc) from exc
    except BillingConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except stripe.StripeError as exc:
        raise HTTPException(status_code=502, detail="Stripe Growth Balance checkout is unavailable") from exc


@router.post(
    "/customer/workspace/{project_id}/growth-balance/verify",
    response_model=CustomerAutopilotOverview,
)
def verify_workspace_growth_balance_checkout(
    project_id: UUID,
    payload: CustomerGrowthBalanceVerifyRequest,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerAutopilotOverview:
    _, customer_token = _project_access(session_token, project_id)
    try:
        pending = growth_balance_service.pending(payload.session_id)
        if pending is None:
            raise HTTPException(status_code=401, detail="Growth Balance Checkout Session is not pending")
        session = retrieve_launch_checkout(settings=settings, session_id=payload.session_id)
        metadata = stripe_field(session, "metadata") or {}
        amount_total = int(stripe_field(session, "amount_total", 0))
        currency = str(stripe_field(session, "currency", "")).lower()
        verified = (
            str(stripe_field(session, "id", "")) == payload.session_id
            and str(stripe_field(session, "client_reference_id", "")) == str(project_id)
            and str(stripe_field(metadata, "partizan_project_id", "")) == str(project_id)
            and stripe_field(metadata, "partizan_entitlement") == "growth_balance_topup"
            and int(stripe_field(metadata, "partizan_amount_cents", 0))
            == int(pending.get("amount_cents") or 0)
            and stripe_field(session, "mode") == "payment"
            and stripe_field(session, "payment_status") == "paid"
            and amount_total == int(pending.get("amount_cents") or 0)
            and currency == "usd"
        )
        if not verified:
            raise HTTPException(status_code=401, detail="Growth Balance payment could not be verified")
        credited = growth_balance_service.credit_paid_checkout(
            project_id,
            session_id=payload.session_id,
            amount_cents=amount_total,
            currency=currency,
            stripe_customer_id=(
                str(stripe_field(stripe_field(session, "customer"), "id", stripe_field(session, "customer")))
                if stripe_field(session, "customer")
                else None
            ),
        )
        if not credited:
            raise HTTPException(
                status_code=401,
                detail="Growth Balance payment is not linked to this project",
            )
        return customer_autopilot_service.overview(project_id, customer_token)
    except HTTPException:
        raise
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise _account_error(exc) from exc
    except BillingConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except stripe.StripeError as exc:
        raise HTTPException(status_code=502, detail="Stripe Growth Balance verification failed") from exc


@router.post(
    "/customer/workspace/{project_id}/preview-research",
    response_model=CustomerPreviewConfirmationResponse,
)
async def continue_workspace_preview_research(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerPreviewConfirmationResponse:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return await customer_funnel_service.continue_preview_research(project_id, customer_token)
    except (
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
        ValueError,
        RuntimeError,
    ) as exc:
        raise _account_error(exc) from exc


@router.post(
    "/customer/workspace/{project_id}/deep-research",
    response_model=CustomerResearchResponse,
)
async def start_workspace_deep_research(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerResearchResponse:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return await customer_funnel_service.start_deep_research(project_id, customer_token)
    except (
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
        CustomerPaymentRequiredError,
        ValueError,
        RuntimeError,
    ) as exc:
        raise _account_error(exc) from exc


@router.post(
    "/customer/workspace/{project_id}/clarifications",
    response_model=CustomerResearchResponse,
)
async def answer_workspace_clarification(
    project_id: UUID,
    payload: CustomerClarificationAnswerRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerResearchResponse:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return await customer_funnel_service.answer_clarification(
            project_id,
            customer_token,
            payload,
        )
    except (
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
        CustomerPaymentRequiredError,
        KeyError,
        ValueError,
        RuntimeError,
    ) as exc:
        raise _account_error(exc) from exc


@router.post(
    "/customer/workspace/{project_id}/meta/connect",
    response_model=CustomerMetaConnectResponse,
)
def begin_workspace_meta_oauth(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerMetaConnectResponse:
    _, customer_token = _project_access(session_token, project_id)
    try:
        url = customer_meta_oauth_service.begin(
            project_id,
            customer_token,
            return_path="/workspace",
        )
        return CustomerMetaConnectResponse(authorization_url=url)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise _account_error(exc) from exc
    except CustomerMetaOAuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/meta/options",
    response_model=CustomerMetaOptionsView,
)
def get_workspace_meta_options(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerMetaOptionsView:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return customer_meta_oauth_service.options(project_id, customer_token)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise _account_error(exc) from exc


@router.post(
    "/customer/workspace/{project_id}/meta/connection",
    response_model=CustomerAutopilotOverview,
)
def save_workspace_meta_connection(
    project_id: UUID,
    payload: CustomerMetaConnectionRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> CustomerAutopilotOverview:
    _, customer_token = _project_access(session_token, project_id)
    try:
        customer_meta_oauth_service.connect(project_id, customer_token, payload)
        return customer_autopilot_service.overview(project_id, customer_token)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise _account_error(exc) from exc
    except CustomerMetaOAuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
