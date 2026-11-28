"""Keep the submitted input separately from mutable and model-derived product facts."""

from datetime import UTC, datetime

PRODUCT_SOURCE_NAMESPACE = "customer_product_original_sources"


def record_original_source(store, project_id, *, description, product_link, website_url=None):
    store.put_if_absent(
        PRODUCT_SOURCE_NAMESPACE,
        str(project_id),
        {
            "project_id": str(project_id),
            "description": str(description or ""),
            "product_link": str(product_link or ""),
            "website_url": str(website_url or ""),
            "recorded_at": datetime.now(UTC).isoformat(),
            "provided_by": "PROJECT_CREATOR",
        },
    )
