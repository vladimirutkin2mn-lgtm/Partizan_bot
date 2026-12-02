from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl

from app.runtime_store import RuntimeStateStore, get_runtime_store

if TYPE_CHECKING:
    from app.distribution_schemas import DistributionActionView
    from app.meta_ad_preview import MetaAdPreview


class MetaPreviewReference(BaseModel):
    project_id: UUID
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


def preview_for_meta_action(store: RuntimeStateStore, product_id: UUID) -> MetaAdPreview | None:
    # The paid play belongs to a product. Only a unique owning customer project
    # can supply the creative and destination for that product.
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
    from app.meta_ad_preview import current_meta_ad_preview, has_meta_ad_preview

    projects = store.list_namespace(CUSTOMER_PROJECT_NAMESPACE, match={"product_id": str(product_id)})
    if not any(
        project.get("meta_ad_preview_enabled")
        or (project.get("id") and has_meta_ad_preview(UUID(project["id"])))
        for project in projects
    ):
        return None
    if len(projects) != 1:
        raise ValueError("Cannot choose a Meta ad preview across multiple customer projects")
    project = projects[0]
    if project.get("meta_ad_preview_enabled") is False:
        raise ValueError("The customer has disabled the Meta channel")
    preview = current_meta_ad_preview(project)
    if preview is None:
        raise ValueError("Prepare the updated Meta ad in Channels before staging")
    if preview.product_id != product_id or str(preview.project_id) != project["id"]:
        raise ValueError("Meta ad preview does not belong to this project and product")
    return preview


def resolve_meta_preview(
    action: DistributionActionView, product_id: UUID, reference: MetaPreviewReference,
) -> MetaAdPreview:
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
    from app.meta_ad_preview import get_meta_ad_preview

    owner = get_runtime_store().get(CUSTOMER_PROJECT_NAMESPACE, str(reference.project_id))
    if owner is None or owner.get("product_id") != str(product_id):
        raise ValueError("The prepared Meta ad project no longer owns the product")
    if owner.get("meta_ad_preview_enabled") is False:
        raise ValueError("The customer has disabled the Meta channel")
    if action.operational_metadata.get("meta_preview") != reference.model_dump(mode="json"):
        raise ValueError("Meta ad preview does not match the campaign action")
    preview = get_meta_ad_preview(reference.project_id, reference.version)
    if (
        preview is None
        or preview.product_id != product_id
        or preview.project_id != reference.project_id
        or preview.version != reference.version
        or not action.operational_metadata.get("destination_url")
        or HttpUrl(action.operational_metadata["destination_url"]) != HttpUrl(str(preview.destination_url))
    ):
        raise ValueError("The prepared Meta ad version or destination is unavailable")
    return preview
