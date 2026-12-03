"""Private workspace feedback on an exact version of a Meta ad draft."""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.runtime_store import get_runtime_store


class MetaAdFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    feedback: str = Field(min_length=1, max_length=2000)


def get_meta_ad_feedback(project_id: UUID, product_id: UUID, version: str) -> str | None:
    record = get_runtime_store().get("meta_ad_preview_feedback", f"{project_id}:{product_id}:{version}")
    return record["feedback"] if record else None


def save_meta_ad_feedback(project_id: UUID, product_id: UUID, note: MetaAdFeedback) -> None:
    store = get_runtime_store()
    key = f"{project_id}:{product_id}:{note.version}"
    namespace = "meta_ad_preview_feedback"
    previous = store.get(namespace, key)
    if previous and previous["feedback"] == note.feedback:
        return
    record = {
        "project_id": str(project_id),
        "product_id": str(product_id),
        **note.model_dump(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    saved = (
        store.compare_and_swap(namespace, key, previous, record)
        if previous else store.put_if_absent(namespace, key, record)
    )
    if not saved and get_meta_ad_feedback(project_id, product_id, note.version) != note.feedback:
        raise ValueError("Feedback changed while saving. Reload the preview and try again.")
