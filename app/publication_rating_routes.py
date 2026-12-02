from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from app.customer_account_routes import _project_access, _session_cookie
from app.customer_funnel import customer_funnel_service
from app.publication_ratings import RatedPublication, RatingConflict, RatingInput, publication_rating

router = APIRouter(tags=["customer-publications"])
_RATING = "/customer/workspace/{project_id}/publications/{action_id}/rating"


def _scope(
    project_id: UUID, session_token: Annotated[str | None, Depends(_session_cookie)]
) -> tuple[UUID, UUID]:
    account, token = _project_access(session_token, project_id)
    project = customer_funnel_service.get_project_payload(project_id, token)
    if not project.get("product_id") or project.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Publication not found")
    return UUID(project["product_id"]), account.account_id


def _rating(project_id, action_id, scope, submission=None) -> RatedPublication:
    product_id, owner_id = scope
    try:
        return publication_rating(project_id, product_id, owner_id, action_id, submission)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Confirmed publication with text not found") from exc
    except RatingConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(_RATING)
def get_rating(
    project_id: UUID, action_id: UUID, scope: Annotated[tuple[UUID, UUID], Depends(_scope)]
) -> RatedPublication:
    return _rating(project_id, action_id, scope)


@router.put(_RATING)
def save_rating(
    project_id: UUID,
    action_id: UUID,
    payload: RatingInput,
    scope: Annotated[tuple[UUID, UUID], Depends(_scope)],
) -> RatedPublication:
    return _rating(project_id, action_id, scope, payload)
