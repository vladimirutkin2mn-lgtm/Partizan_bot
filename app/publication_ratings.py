"""Owner feedback on a particular version of an actually published text."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.action_preparation_basis import content_fingerprint
from app.distribution_reporting import confirmed_publication_at
from app.runtime_store import get_runtime_store


class RatingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    verdict: Literal["up", "down"]
    comment: str = Field(default="", max_length=500)
    suggested_text: str = Field(default="", max_length=1000)
    content_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_revision: UUID | None


class RatingView(BaseModel):
    verdict: Literal["up", "down"]
    comment: str
    suggested_text: str
    revision: UUID
    updated_at: datetime


class RatedPublication(BaseModel):
    action_id: UUID
    content_text: str
    content_version: str
    rating: RatingView | None


class RatingConflict(ValueError):
    pass


def _namespace(project_id: UUID) -> str:
    return f"publication_ratings_{project_id}"


def _published_action(store, product_id: UUID, action_id: UUID) -> dict:
    action = store.get("distribution_action", str(action_id))
    if not action or str(action.get("id")) != str(action_id):
        raise KeyError(action_id)
    experiment_id = action.get("experiment_id")
    if experiment_id:
        experiment = store.get("distribution_experiment", str(experiment_id))
        if not experiment or str(experiment.get("id")) != str(experiment_id):
            raise KeyError(action_id)
    else:
        # Some earlier action records have only the experiment -> action relationship.
        matches = [
            row
            for row in store.list_namespace("distribution_experiment")
            if str(row.get("action_id")) == str(action_id)
        ]
        if len(matches) != 1:
            raise KeyError(action_id)
        experiment = matches[0]
    if str(experiment.get("product_id")) != str(product_id) or str(experiment.get("action_id")) != str(
        action_id
    ):
        raise KeyError(action_id)
    published = confirmed_publication_at(
        store,
        action_id,
        str(action.get("platform") or "OTHER"),
        action.get("status"),
        action.get("executed_at"),
    )
    if not published or published > datetime.now(UTC) or not str(action.get("content_text") or "").strip():
        raise KeyError(action_id)
    return action


def publication_rating(
    project_id: UUID, product_id: UUID, owner_id: UUID, action_id: UUID, submission: RatingInput | None = None
) -> RatedPublication:
    store = get_runtime_store()
    action = _published_action(store, product_id, action_id)
    text = action["content_text"]
    version = content_fingerprint(text)
    key = f"{product_id}:{owner_id}:{action_id}:{version}"
    namespace = _namespace(project_id)
    saved = store.get(namespace, key)
    if submission is not None:
        if submission.content_version != version:
            raise RatingConflict(
                "The published text has changed. Reopen the publication to rate this version."
            )
        values = submission.model_dump(include={"verdict", "comment", "suggested_text"})
        # A retry after a lost response must return the original, successful write.
        if saved is None or any(saved[field] != value for field, value in values.items()):
            actual_revision = saved["revision"] if saved else None
            expected_revision = str(submission.expected_revision) if submission.expected_revision else None
            if actual_revision != expected_revision:
                raise RatingConflict("This rating changed. Reload it before saving your edits.")
            record = {
                **values,
                "project_id": str(project_id),
                "product_id": str(product_id),
                "owner_id": str(owner_id),
                "action_id": str(action_id),
                "content_version": version,
                "text": text,
                "platform": action.get("platform"),
                "action_type": action.get("action_type"),
                "revision": str(uuid4()),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            if saved is None:
                written = store.put_if_absent(namespace, key, record)
            else:
                written = store.compare_and_swap(namespace, key, saved, record)
            if not written:
                latest = store.get(namespace, key)
                if latest is None or any(latest[field] != value for field, value in values.items()):
                    raise RatingConflict("This rating changed. Reload it before saving your edits.")
                record = latest
            saved = record
    return RatedPublication(
        action_id=action_id,
        content_text=text,
        content_version=version,
        rating=RatingView.model_validate(saved) if saved else None,
    )


def rating_examples(project_id: UUID | None, product_id: UUID, platform: str, action_type: str) -> list[dict]:
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE

    store = get_runtime_store()
    if project_id is None:
        candidates = [
            row
            for row in store.list_namespace(CUSTOMER_PROJECT_NAMESPACE)
            if str(row.get("product_id")) == str(product_id) and not row.get("deleted_at")
        ]
        if len(candidates) != 1:
            return []
        project = candidates[0]
        project_id = UUID(project["id"])
    else:
        project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    if (
        not project
        or project.get("deleted_at")
        or str(project.get("product_id")) != str(product_id)
        or not project.get("customer_account_id")
    ):
        return []
    rows = [
        row
        for row in store.list_namespace(_namespace(project_id))
        if row.get("project_id") == str(project_id)
        and row.get("product_id") == str(product_id)
        and row.get("owner_id") == str(project["customer_account_id"])
        and row.get("platform") == platform
        and row.get("action_type") == action_type
    ]
    examples = []
    for row in sorted(rows, key=lambda rating: (rating["updated_at"], rating["revision"]), reverse=True):
        try:
            action = _published_action(store, product_id, UUID(row["action_id"]))
        except KeyError:
            continue
        if content_fingerprint(action["content_text"]) != row["content_version"]:
            continue
        examples.append(
            {
                "action_id": row["action_id"],
                "content_version": row["content_version"],
                "revision": row["revision"],
                "verdict": row["verdict"],
                "text": row["text"][:600],
                "comment": row["comment"][:300],
                "suggested_text": row["suggested_text"][:600],
            }
        )
        if len(examples) == 4:
            break
    return examples
