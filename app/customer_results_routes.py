from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from app.config import Settings, get_settings
from app.customer_account_routes import _account_error, _project_access, _session_cookie
from app.customer_funnel import (
    CustomerProjectAccessError,
    CustomerProjectNotFoundError,
    customer_funnel_service,
)
from app.customer_results_connection import (
    ResultsConnectionTest,
    ResultsConnectionView,
    ResultsSelection,
    ResultsTestReceipt,
    configure_results,
    receive_test,
    results_connection,
)
from app.distribution_event_ingestion import (
    DISTRIBUTION_EVENT_KEY_HEADER,
    DistributionEventKeyCreateView,
    distribution_event_key_service,
)
from app.distribution_event_routes import _require_event_key
from app.meta_ad_preview import current_meta_ad_preview, has_meta_ad_preview
from app.meta_campaign_delivery import meta_ad_destination_summary

router = APIRouter(tags=["customer-results"])
_CONNECT = "/customer/workspace/{project_id}/results-connection"


class ResultsKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replace: StrictBool = False


def _owned_project(project_id: UUID, session_token: Annotated[str | None, Depends(_session_cookie)]) -> dict:
    _, customer_token = _project_access(session_token, project_id)
    try:
        return customer_funnel_service.get_project_payload(project_id, customer_token)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise _account_error(exc) from exc


def _product_id(project: dict) -> UUID:
    if not project.get("product_id"):
        raise HTTPException(status_code=409, detail="Complete product setup first")
    return UUID(str(project["product_id"]))


def _connection_with_destinations(
    project: dict, product_id: UUID | None, settings: Settings,
) -> ResultsConnectionView:
    view = results_connection(product_id, settings.partizan_public_base_url)
    link = project.get("reference_url") or project.get("product_link") or project.get("website_url")
    if link:
        view.product_destination = meta_ad_destination_summary(str(link))
    if product_id is not None and has_meta_ad_preview(UUID(str(project["id"]))):
        preview = current_meta_ad_preview(project)
        if preview is not None:
            view.meta_draft_destination = meta_ad_destination_summary(preview.destination_url)
        view.meta_draft_requires_review = view.meta_draft_destination is None
    return view


@router.get(_CONNECT)
def get_results_connection(
    project: Annotated[dict, Depends(_owned_project)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ResultsConnectionView:
    product_id = _product_id(project) if project.get("product_id") else None
    return _connection_with_destinations(project, product_id, settings)


@router.put(_CONNECT)
def put_results_connection(
    payload: ResultsSelection,
    project: Annotated[dict, Depends(_owned_project)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ResultsConnectionView:
    product_id = _product_id(project)
    try:
        configure_results(
            product_id,
            payload,
            project.get("product_link") or project.get("website_url"),
            project_id=UUID(str(project["id"])),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _connection_with_destinations(project, product_id, settings)


@router.post(_CONNECT + "/key")
def issue_results_key(
    payload: ResultsKeyRequest, response: Response, project: Annotated[dict, Depends(_owned_project)]
) -> DistributionEventKeyCreateView:
    product_id = _product_id(project)
    response.headers["Cache-Control"] = "no-store"
    if payload.replace:
        return distribution_event_key_service.rotate(product_id)
    try:
        return distribution_event_key_service.create(product_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/v1/products/{product_id}/results-connection/test")
def test_results_connection(
    product_id: UUID,
    payload: ResultsConnectionTest,
    event_key: Annotated[str | None, Header(alias=DISTRIBUTION_EVENT_KEY_HEADER)] = None,
) -> ResultsTestReceipt:
    issued_at = _require_event_key(product_id, event_key)
    try:
        return receive_test(product_id, issued_at, payload)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
