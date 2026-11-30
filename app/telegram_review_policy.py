"""Per-customer Telegram review policy, independent of channel/transport grants.

Legacy AUTO and ENABLED values authorize neither a new automatic approval policy
nor bypassing review. Only an explicit separate policy can delegate approval.
There is deliberately no customer mutation for opting into AUTOMATIC here.
"""

from typing import Literal

TelegramReviewPolicy = Literal["REQUIRE_APPROVAL", "AUTOMATIC"]
TELEGRAM_REVIEW_POLICY_KEY = "telegram_review_policy"


def telegram_review_policy(project: dict) -> TelegramReviewPolicy:
    return "AUTOMATIC" if project.get(TELEGRAM_REVIEW_POLICY_KEY) == "AUTOMATIC" else "REQUIRE_APPROVAL"


def customer_telegram_review_required(store, product_id) -> bool:
    """Customer policy wins over a shared/mixed mandate's automatic approval.

    Operator-only products keep their existing explicit mandate semantics. Any
    active customer binding requiring review makes the customer path fail closed.
    """
    return any(
        telegram_review_policy(project) == "REQUIRE_APPROVAL"
        for project in store.list_namespace("customer_acquisition_projects")
        if str(project.get("product_id")) == str(product_id) and not project.get("deleted_at")
    )
