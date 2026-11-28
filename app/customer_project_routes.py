from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, HTTPException, Response, status

from app.customer_account import (
    CUSTOMER_ACCOUNT_NAMESPACE,
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    CustomerAccountConflictError,
    customer_account_service,
)
from app.customer_funnel import (
    CUSTOMER_PROJECT_NAMESPACE,
    CustomerProjectAccessError,
    CustomerProjectNotFoundError,
    customer_funnel_service,
)
from app.customer_product_card import ProductCardService
from app.customer_product_rescan import ProductRescanService
from app.customer_project_schemas import (
    CustomerAccountCreateProjectRequest,
    CustomerAccountCreateProjectResponse,
    CustomerAccountProjectNavView,
    CustomerProductCardConfirmRequest,
    CustomerProductCardDraftRequest,
    CustomerProductRescanConfirmRequest,
)
from app.customer_schemas import CustomerPreviewRequest
from app.runtime_store import get_runtime_store

router = APIRouter(tags=["customer-account-projects"])

_PROJECT_TYPE_LABELS = {
    "WEBSITE_PRODUCT": "Website or product",
    "TELEGRAM_COMMUNITY": "Telegram channel or group",
    "SOCIAL_ACCOUNT": "Social account",
    "APP": "App",
    "BUSINESS_SERVICE": "Business or service",
    "OTHER": "Other",
}


def _session_cookie(
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> str | None:
    return session_token


def _require_account(session_token: str | None) -> dict:
    try:
        return customer_account_service.account_for_session(session_token)
    except CustomerAccountAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _customer_brief(project: dict) -> str:
    saved = str(project.get("customer_brief") or "").strip()
    if saved:
        return saved
    raw = str(project.get("brief") or "").strip()
    if project.get("project_type") and "\n\n" in raw and raw.startswith("Promoted asset:"):
        return raw.split("\n\n", 1)[1].strip()
    return raw


@router.get(
    "/customer/account/projects",
    response_model=list[CustomerAccountProjectNavView],
)
def list_customer_account_projects(
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> list[CustomerAccountProjectNavView]:
    account = _require_account(session_token)
    store = get_runtime_store()
    projects: list[CustomerAccountProjectNavView] = []
    for project_id_raw in account.get("project_ids", []):
        project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id_raw))
        if project is None or project.get("deleted_at"):
            continue
        created_at = datetime.fromisoformat(str(project["created_at"]))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        fallback_name = f"{project.get('market') or 'Project'} · {project.get('goal') or 'Acquisition'}"
        projects.append(
            CustomerAccountProjectNavView(
                project_id=UUID(str(project["id"])),
                name=str(project.get("project_name") or fallback_name),
                project_type=project.get("project_type"),
                reference_url=project.get("reference_url") or project.get("website_url"),
                brief=_customer_brief(project),
                market=str(project.get("market") or ""),
                goal=str(project.get("goal") or ""),
                budget_usd=int(project.get("budget_usd") or 1),
                created_at=created_at,
            )
        )
    projects.sort(key=lambda item: item.created_at, reverse=True)
    return projects


@router.post(
    "/customer/account/projects",
    response_model=CustomerAccountCreateProjectResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_customer_account_project(
    payload: CustomerAccountCreateProjectRequest,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> CustomerAccountCreateProjectResponse:
    _require_account(session_token)
    type_label = _PROJECT_TYPE_LABELS[payload.project_type]
    enriched_brief = f"Promoted asset: {payload.name}\nAsset type: {type_label}\n\n{payload.brief}"
    preview = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief=enriched_brief,
            website_url=payload.reference_url,
            market=payload.market,
            goal=payload.goal,
            budget_usd=payload.budget_usd,
        ),
        submitted_brief=payload.brief,
    )
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    if project is None:
        raise HTTPException(status_code=500, detail="New project could not be created")
    project["project_name"] = payload.name
    project["project_type"] = payload.project_type
    project["reference_url"] = str(payload.reference_url) if payload.reference_url else None
    project["customer_brief"] = payload.brief
    project["understanding_confirmed"] = False
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)

    try:
        account = customer_account_service.claim_project(
            session_token=session_token,
            project_id=preview.project_id,
            customer_token=preview.customer_token,
        )
    except (
        CustomerAccountAuthenticationError,
        CustomerAccountConflictError,
        CustomerProjectNotFoundError,
        CustomerProjectAccessError,
    ) as exc:
        current = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
        if current is not None and not current.get("customer_account_id"):
            store.delete(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
            store.delete("customer_product_original_sources", str(preview.project_id))
        if isinstance(exc, CustomerAccountAuthenticationError):
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Prepare understanding as part of project creation; no separate Rescan step.
    await ProductCardService(store).draft(
        preview.project_id,
        str(account.account_id),
        analyze=True,
        refresh_source=True,
    )
    return CustomerAccountCreateProjectResponse(project_id=preview.project_id, account=account)


@router.delete(
    "/customer/account/projects/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_customer_account_project(
    project_id: UUID,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> Response:
    account = _require_account(session_token)
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    if project is None or project.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Customer project not found")

    account_id = str(account["id"])
    if str(project.get("customer_account_id") or "") != account_id:
        raise HTTPException(status_code=403, detail="This project does not belong to this account")

    now = datetime.now(UTC).isoformat()
    project["deleted_at"] = now
    project["deleted_by_account_id"] = account_id
    project["updated_at"] = now
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), project)

    access_key = f"{account_id}:{project_id}"
    store.delete(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, access_key)

    account["project_ids"] = [
        str(item) for item in account.get("project_ids", []) if str(item) != str(project_id)
    ]
    account["updated_at"] = now
    store.put(CUSTOMER_ACCOUNT_NAMESPACE, account_id, account)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/customer/account/projects/{project_id}/product")
@router.get("/customer/account/projects/{project_id}/product/rescan", deprecated=True)
def get_product_rescan(
    project_id: UUID,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> dict:
    account = _require_account(session_token)
    try:
        return ProductRescanService(get_runtime_store()).current(project_id, str(account["id"]))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/customer/account/projects/{project_id}/product/draft")
async def draft_product_card(
    project_id: UUID,
    payload: CustomerProductCardDraftRequest,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> dict:
    account = _require_account(session_token)
    try:
        return await ProductCardService(get_runtime_store()).draft(
            project_id,
            str(account["id"]),
            **payload.model_dump(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/customer/account/projects/{project_id}/product/confirm")
async def save_product_card(
    project_id: UUID,
    payload: CustomerProductCardConfirmRequest,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> dict:
    account = _require_account(session_token)
    try:
        return await ProductCardService(get_runtime_store()).save(project_id, str(account["id"]), payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/customer/account/projects/{project_id}/product/rescan", deprecated=True)
async def scan_account_product(
    project_id: UUID,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> dict:
    account = _require_account(session_token)
    try:
        return await ProductRescanService(get_runtime_store()).scan(project_id, str(account["id"]))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/customer/account/projects/{project_id}/product/rescan/confirm", deprecated=True)
def confirm_account_product_rescan(
    project_id: UUID,
    payload: CustomerProductRescanConfirmRequest,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> dict:
    account = _require_account(session_token)
    try:
        return ProductRescanService(get_runtime_store()).confirm(
            project_id,
            str(account["id"]),
            scan_id=payload.scan_id,
            name=payload.name,
            description=payload.description,
            value_proposition=payload.value_proposition,
            known_audience=payload.known_audience,
            change_reason=payload.change_reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
