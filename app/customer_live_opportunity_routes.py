from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator

from app.config import get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    customer_account_service,
)
from app.customer_funnel import CustomerProjectAccessError, CustomerProjectNotFoundError
from app.customer_live_opportunities import (
    CustomerLiveOpportunityView,
    customer_live_opportunity_service,
)
from app.customer_research_communities import (
    CustomerResearchCommunityView,
    customer_research_community_service,
)
from app.customer_telegram_communities import (
    CustomerTelegramCommunityView,
    customer_telegram_community_service,
)
from app.customer_telegram_discovery_diagnostics import (
    CustomerTelegramDiscoveryView,
    customer_telegram_discovery_service,
)
from app.telegram_search_requests import ManualSearchView
from app.telegram_search_sources import Selection

router = APIRouter(tags=["customer-live-opportunities"])


def _session_cookie(
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> str | None:
    return session_token


def _require_project_access(project_id: UUID, session_token: str | None, *, live_only: bool = False) -> None:
    try:
        if live_only:
            customer_account_service.read_project_for_session(
                session_token=session_token, project_id=project_id,
            )
            return
        customer_account_service.project_access(
            session_token=session_token,
            project_id=project_id,
        )
    except CustomerAccountAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except CustomerProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Customer project not found") from exc
    except CustomerProjectAccessError as exc:
        raise HTTPException(status_code=403, detail="This project does not belong to this account") from exc


@router.get(
    "/customer/workspace/{project_id}/live-opportunities",
    response_model=list[CustomerLiveOpportunityView],
)
def list_customer_live_opportunities(
    project_id: UUID,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> list[CustomerLiveOpportunityView]:
    _require_project_access(project_id, session_token)
    return customer_telegram_community_service.live_for_project(
        project_id, customer_live_opportunity_service.list_for_project(project_id)
    )


@router.get(
    "/customer/workspace/{project_id}/research-communities",
    response_model=list[CustomerResearchCommunityView],
)
def list_customer_research_communities(
    project_id: UUID,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> list[CustomerResearchCommunityView]:
    _require_project_access(project_id, session_token)
    return customer_telegram_community_service.research_for_project(
        project_id, customer_research_community_service.list_for_project(project_id)
    )


@router.get(
    "/customer/workspace/{project_id}/telegram-communities",
    response_model=list[CustomerTelegramCommunityView],
)
def get_customer_telegram_communities(
    project_id: UUID,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> list[CustomerTelegramCommunityView]:
    _require_project_access(project_id, session_token)
    return customer_telegram_community_service.for_project(project_id)


@router.get(
    "/customer/workspace/{project_id}/telegram-discovery",
    response_model=CustomerTelegramDiscoveryView,
)
def get_customer_telegram_discovery(
    project_id: UUID,
    response: Response,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> CustomerTelegramDiscoveryView:
    """Read-only source and retry diagnostics, scoped to the project's owner."""
    _require_project_access(project_id, session_token, live_only=True)
    response.headers["Cache-Control"] = "no-store"
    return customer_telegram_discovery_service.for_project(project_id)


class ManualSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    source: Selection | None = None

    @field_validator("source")
    @classmethod
    def _source_if_supplied(cls, value):
        # Only a legacy request that omits the field may trigger an ordinary search.
        if value is None:
            raise ValueError("Select a discovery source")
        return value


def _require_search_origin(request: Request) -> None:
    origin = get_settings().partizan_public_base_url
    if (
        not origin or request.headers.getlist("origin") != [origin]
        or request.headers.getlist("x-partizan-manual-search") != ["1"]
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json"
        or request.query_params
    ):
        raise HTTPException(status_code=403, detail="Search request rejected")


@router.post(
    "/customer/workspace/{project_id}/telegram-discovery/requests",
    response_model=ManualSearchView,
    dependencies=[Depends(_require_search_origin)],
)
def request_customer_telegram_search(
    project_id: UUID,
    payload: ManualSearchRequest,
    response: Response,
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> ManualSearchView:
    """Queue one request. Only the recurring worker can run the search."""
    _require_project_access(project_id, session_token, live_only=True)
    response.headers["Cache-Control"] = "no-store"
    return customer_telegram_discovery_service.search_requests.enqueue(
        project_id, payload.request_id, source=payload.source,
    )
