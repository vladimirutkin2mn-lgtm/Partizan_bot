"""Check that research still belongs to the selected audience of its product."""

from uuid import UUID

from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore
from app.schemas import ICPGenerationResponse, ProductProfileView

ICP_NAMESPACE = "icp_generation"


def require_current_audience(
    store: RuntimeStateStore,
    product_id: UUID | str,
    product_revision_id: str | None,
    audience_revision_id: UUID | str | None,
    *,
    icp_id: UUID | str | None = None,
) -> None:
    require_current_result(store, product_id, product_revision_id)
    selection = store.get(ICP_NAMESPACE, str(product_id)) or {}
    active_revision = selection.get("audience_revision_id")
    if audience_revision_id is None and not active_revision:
        return
    if (
        not active_revision
        or active_revision != str(audience_revision_id)
        or selection.get("product_revision_id") != product_revision_id
        or (icp_id is not None and str(icp_id) not in selection.get("selected_icp_ids", []))
    ):
        raise KeyError("AUDIENCE_DEPENDENCY_STALE")


def assert_current_selection(
    store: RuntimeStateStore, product: ProductProfileView, result: ICPGenerationResponse,
) -> str:
    if result.product_id != product.id:
        raise ValueError("AUDIENCE_PRODUCT_MISMATCH")
    revision = assert_source_current(store, product)
    if result.product_revision_id and result.product_revision_id != revision:
        raise ValueError("PRODUCT_DEPENDENCY_STALE")
    try:
        require_current_audience(
            store, product.id, result.product_revision_id, result.audience_revision_id,
        )
    except KeyError as exc:
        raise ValueError(exc.args[0]) from exc
    return revision
