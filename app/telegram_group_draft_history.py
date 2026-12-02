"""Review history for one customer-owned Telegram group and account."""

from app.customer_telegram_communities import public_telegram_url


class TelegramGroupReviewChanged(ValueError):
    """The selected opportunity, account or review state changed during preparation."""


def telegram_group_review_already_handled(store, play, scope) -> bool:
    # Opportunity IDs change when discovery refreshes the same group. A pending
    # draft keeps its group reserved; a resolved draft consumes its original opportunity.
    group_url = scope.target_url.casefold()
    for experiment in store.list_namespace("distribution_experiment"):
        if experiment.get("product_id") != str(play.product_id):
            continue
        action = store.get("distribution_action", str(experiment.get("action_id"))) or {}
        if (
            action.get("experiment_id") != experiment.get("id")
            or action.get("platform") != "TELEGRAM"
            or action.get("action_type") != "STANDALONE_POST"
            or (public_telegram_url(action.get("target_url")) or "").casefold() != group_url
        ):
            continue
        metadata = action.get("operational_metadata") or {}
        if metadata.get("telegram_group_review_only"):
            if (
                metadata.get("customer_project_id") != str(scope.project_id)
                or str(metadata.get("telegram_draft_account_id")) != str(scope.telegram_user_id)
            ):
                continue
        elif action.get("distribution_identity_id") != str(scope.identity_id):
            # Legacy actions bind the account through its configured Distribution Identity.
            continue
        if (
            action.get("status") in {"PREPARED", "APPROVED"}
            or action.get("opportunity_id") == str(play.opportunity_id)
        ):
            return True
    return False
