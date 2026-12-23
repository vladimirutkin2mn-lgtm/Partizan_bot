"""Read the current product dependencies once when preparing a card for review."""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError

from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore, RuntimeStateStore
from app.schemas import ICPGenerationResponse
from app.telegram_community_registry import TelegramCommunityRegistry


def product_change_impact(store: RuntimeStateStore, project: dict, product: dict) -> dict | None:
    if product.get("status") != "CONFIRMED":
        return None
    unknown = dict(
        segments=None, communities=None, confirmed_communities=None,
        research_ready=False, preview_found=False, active_telegram=False,
    )
    key = str(product.get("id") or "")
    if (
        not key or project.get("product_id") != key
        or store.list_namespace("customer_acquisition_projects", match={"product_id": key}) != [project]
    ):
        return unknown

    from app.telegram_search_requests import TelegramSearchRequests

    revision = product_revision(product)
    try:
        active = TelegramSearchRequests(store).discovery_allowed(
            UUID(str(project["id"])), UUID(key), now=datetime.now(UTC),
        )
    except (ValueError, TypeError, KeyError):
        active = False
    impact = {
        **unknown,
        "research_ready": project.get("research_state") == "READY"
        and project.get("research_product_revision_id") in (None, revision),
        "preview_found": bool((project.get("preview") or {}).get("free_opportunity")),
        "active_telegram": active,
    }
    row = store.get("icp_generation", key)
    if row is None:
        impact["segments"] = 0
    else:
        try:
            result = ICPGenerationResponse.model_validate(row)
        except ValidationError:
            return impact
        if (
            str(result.product_id) != key or result.ranked_count != len(result.icps)
            or any(icp.product_id != result.product_id for icp in result.icps)
        ):
            return impact
        current = result.product_revision_id == revision or (
            not product.get("revision_id") and result.product_revision_id is None
        )
        impact["segments"] = result.ranked_count if current else 0
    try:
        rows = TelegramCommunityRegistry(store).list_for_product(key)
        impact["communities"] = len(rows)
        # Hydrate from one consistent pair of inputs, without two database reads per community.
        inputs = MemoryRuntimeStateStore()
        inputs.put("product_intake", key, {"product": product})
        if row is not None:
            inputs.put("icp_generation", key, row)
        snapshot = TelegramCommunityRegistry(inputs)
        impact["confirmed_communities"] = sum(
            snapshot.hydrate_metadata(item).get("registry_confirmed") is True for item in rows
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        # Unknown counts stay distinct from zero for incomplete historical records.
        pass
    return impact
