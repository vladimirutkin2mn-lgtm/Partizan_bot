from uuid import uuid4

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_review_policy import customer_telegram_review_required, telegram_review_policy


@pytest.mark.parametrize("saved", [None, "AUTO", "ENABLED", "REQUIRE_APPROVAL", True, "invalid"])
def test_legacy_or_invalid_policy_requires_review_even_with_auto_and_enabled_grant(saved):
    project = {"telegram_review_policy": saved, "channel_preferences": {"TELEGRAM": "AUTO"}}
    assert telegram_review_policy(project) == "REQUIRE_APPROVAL"


def test_only_separate_explicit_policy_allows_automatic_approval_and_owner_scope_is_respected():
    store, product, project = MemoryRuntimeStateStore(), uuid4(), uuid4()
    assert not customer_telegram_review_required(store, product)  # Operator-only mandate unchanged.
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product), "telegram_review_policy": "AUTOMATIC",
    })
    assert not customer_telegram_review_required(store, product)
    other = uuid4()
    store.put("customer_acquisition_projects", str(other), {"id": str(other), "product_id": str(uuid4())})
    assert not customer_telegram_review_required(store, product)
    store.put("customer_acquisition_projects", str(project), {"id": str(project), "product_id": str(product)})
    assert customer_telegram_review_required(store, product)
