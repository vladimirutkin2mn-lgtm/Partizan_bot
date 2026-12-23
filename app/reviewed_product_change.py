"""Validate an existing Telegram mandate while revised product research is pending."""

from uuid import UUID

from pydantic import ValidationError

from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE
from app.customer_product_rescan import HISTORY_NAMESPACE, PROJECT_NAMESPACE
from app.distribution_types import DistributionPlatform
from app.product_intake import PRODUCT_INTAKE_NAMESPACE
from app.product_revisions import product_revision
from app.runtime_store import RuntimeStateStore
from app.schemas import ProductProfileView


def reviewed_product_mandate(
    store: RuntimeStateStore, project_id: UUID, project: dict, *,
    expected: ProductProfileView | None = None, require_refresh_marker: bool = False,
) -> GrowthMandateView | None:
    """Read a uniquely bound, owner-reviewed revision. This never grants execution rights."""
    key = project.get("product_id")
    revision = project.get("product_revision_id")
    scan = project.get("product_revision_scan_id")
    if (
        not key or not revision or not scan or project.get("id") != str(project_id)
        or not project.get("customer_account_id") or project.get("understanding_confirmed") is not True
        or project.get("deleted_at") or project.get("archived_at")
        or project.get("status") in {"ARCHIVED", "DELETED"}
        or project.get("research_state") != "NOT_STARTED"
        or project.get("research_requires_refresh") is not True
        or store.list_namespace(PROJECT_NAMESPACE, match={"product_id": key}) != [project]
    ):
        return None
    intake = store.get(PRODUCT_INTAKE_NAMESPACE, key) or {}
    current = intake.get("product") or {}
    history = store.get(HISTORY_NAMESPACE, f"{project_id}:{scan}") or {}
    # Only a card reviewed with the cost notice can trigger a model call.
    # The owner can still see past payments and pause work after a legacy edit.
    if require_refresh_marker and history.get("telegram_refresh_revision_id") != revision:
        return None
    reviewed = history.get("new_product") or {}
    original = history.get("old_product") or {}
    try:
        product = ProductProfileView.model_validate(current)
        mandate = GrowthMandateView.model_validate(store.get(GROWTH_MANDATE_NAMESPACE, key))
        old_revision = product_revision(original)
        reviewed_revision = product_revision(reviewed)
    except (ValidationError, AttributeError, TypeError):
        return None
    if (
        str(product.id) != key or product.status != "CONFIRMED"
        or product.revision_id != revision or product_revision(current) != revision
        or (expected is not None and product != expected)
        or mandate.product_id != product.id or mandate.status == GrowthMandateStatus.REVOKED
        or DistributionPlatform.TELEGRAM not in mandate.allowed_platforms
        or history.get("project_id") != str(project_id) or history.get("product_id") != key
        or history.get("scan_id") != scan or history.get("changed_by") != project["customer_account_id"]
        or not history.get("confirmed_at")
        or reviewed.get("id") != key or reviewed.get("status") != "CONFIRMED"
        or reviewed.get("revision_id") != revision or reviewed_revision != revision
        or original.get("id") != key or original.get("status") != "CONFIRMED"
        # Reconfirming unchanged facts may follow an earlier change before the next worker cycle.
        or (old_revision == revision and not intake.get("starting_move_legacy_invalidated"))
    ):
        return None
    return mandate
