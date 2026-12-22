"""Private owner-only controls. Neither API tokens nor filenames travel in image URLs."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from app import telegram_story_image as images
from app.account_pool_routes import _NO_STORE, _bounded_request
from app.config import get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    CustomerAccountService,
)
from app.customer_funnel import CustomerProjectAccessError, CustomerProjectNotFoundError
from app.runtime_store import get_runtime_store
from app.telegram_story_profiles import Directory, StoryError
from app.telegram_visual_stories import VisualStories

_HEADERS = {**_NO_STORE, "Cross-Origin-Resource-Policy": "same-origin", "Vary": "Cookie"}
Key = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile_id: Key


MediaKey = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{32}|[0-9a-f]{64})$")]
PhotoData = Annotated[str, Field(min_length=4, max_length=images.MAX_PHOTO_BASE64)]


class ReferenceSet(Selection):
    custom_ids: list[Key] = Field(default_factory=list, max_length=3)


class References(ReferenceSet):
    photos_base64: list[PhotoData] = Field(max_length=3, repr=False)


class Generation(ReferenceSet):
    photo_id: Key | None = None
    confirm_generation: StrictBool
    reference_ids: list[MediaKey] = Field(default_factory=list, max_length=2)
    count: int = Field(default=1, ge=1, le=3)


class PhotoReview(Selection):
    photo_id: Key
    confirm_review: StrictBool
    content_base64: str = Field(min_length=4, max_length=images.MAX_PHOTO_BASE64, repr=False)


class Review(Selection):
    draft_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    fingerprint: Key


class Publication(Review):
    confirm_publish: StrictBool


def _error(status, code):
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=_HEADERS)


def _service(request, settings):
    store = get_runtime_store()
    project = UUID(request.path_params["project_id"])
    row = CustomerAccountService(store).read_project_for_session(
        session_token=request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE),
        project_id=project,
    )
    return VisualStories(Directory(store, settings, UUID(row["customer_account_id"]), project))


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request):
            settings = get_settings()
            headers = request.headers
            origin = headers.get("origin")
            image = request.method == "GET" and "image_id" in request.path_params
            if (
                request.query_params
                or headers.get("sec-fetch-site", "same-origin") != "same-origin"
                or (origin is not None and origin != settings.partizan_public_base_url)
                or (not image and headers.get("x-partizan-story") != "1")
                or (
                    request.method == "POST"
                    and (not origin or headers.get("content-type", "").split(";")[0] != "application/json")
                )
            ):
                return _error(403, "REQUEST_REJECTED")
            try:
                if not request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE):
                    raise CustomerAccountAuthenticationError
                # Authorize the owner before accepting any large payload. All other POSTs
                # keep the original small cap, even when Content-Length is absent.
                stories = await run_in_threadpool(_service, request, settings)
                uploads = {review_photo: 1, references: 3}.get(self.endpoint, 0)
                max_body = 2048 + images.MAX_PHOTO_BASE64 * uploads
                bounded = await _bounded_request(request, max_body=max_body)
                if isinstance(bounded, Response):
                    return bounded
                bounded.state.stories = stories
                result = await handler(bounded)
                result.headers.update(_HEADERS)
                return result
            except CustomerAccountAuthenticationError:
                return _error(401, "AUTH_REQUIRED")
            except (CustomerProjectAccessError, CustomerProjectNotFoundError):
                return _error(404, "NOT_FOUND")
            except StoryError as exc:
                return _error(404 if image else 409, exc.code)
            except (RequestValidationError, HTTPException, ValueError):
                return _error(422, "INVALID_REQUEST")
            except Exception:
                return _error(503, "STORY_UNAVAILABLE")

        return private


router = APIRouter(
    prefix="/customer/workspace/{project_id}/telegram/visual-stories",
    route_class=PrivateRoute,
    include_in_schema=False,
)


@router.get("")
def profiles(request: Request):
    return request.state.stories.view()


@router.get("/{profile_id}/images/{image_id}")
def image(request: Request, profile_id: Key, image_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32,64}$")]):
    directory = request.state.stories.directory
    profile = directory.resolve(profile_id)
    return Response(directory.media(profile, image_id), media_type="image/jpeg")


@router.post("/refresh")
async def refresh(request: Request, payload: Selection):
    stories = request.state.stories
    await stories.refresh(payload.profile_id)
    return stories.view()


@router.post("/references")
def references(request: Request, payload: References):
    stories = request.state.stories
    stories.set_references(payload.profile_id, payload.photos_base64, payload.custom_ids)
    return stories.view()


@router.post("/select")
def select(request: Request, payload: Review):
    stories = request.state.stories
    stories.select(payload.profile_id, payload.draft_id, payload.fingerprint)
    return stories.view()


@router.post("/generate", status_code=202)
async def generate(request: Request, payload: Generation, tasks: BackgroundTasks):
    if not payload.confirm_generation:
        raise StoryError("REQUEST_REJECTED")
    stories = request.state.stories
    job = await stories.prepare(
        payload.profile_id, payload.photo_id, count=payload.count,
        reference_ids=payload.reference_ids, custom_ids=payload.custom_ids,
    )
    tasks.add_task(stories.generate, payload.profile_id, job)
    return stories.view()


@router.post("/review-photo", status_code=202)
async def review_photo(request: Request, payload: PhotoReview, tasks: BackgroundTasks):
    if not payload.confirm_review:
        raise StoryError("REQUEST_REJECTED")
    stories = request.state.stories
    try:
        prepared = await run_in_threadpool(images.prepare_photo, payload.content_base64)
    except images.StoryImageError as exc:
        raise StoryError(exc.code) from None
    job = await stories.prepare(payload.profile_id, payload.photo_id, prepared_photo=prepared)
    tasks.add_task(stories.generate, payload.profile_id, job, prepared_photo=prepared)
    return stories.view()


@router.post("/discard")
def discard(request: Request, payload: Review):
    stories = request.state.stories
    stories.discard(payload.profile_id, payload.draft_id, payload.fingerprint)
    return stories.view()


@router.post("/publish")
async def publish(request: Request, payload: Publication):
    if not payload.confirm_publish:
        raise StoryError("REQUEST_REJECTED")
    stories = request.state.stories
    await stories.publish(payload.profile_id, payload.draft_id, payload.fingerprint)
    return stories.view()
