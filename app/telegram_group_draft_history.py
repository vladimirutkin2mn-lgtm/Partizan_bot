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


def pending_group_review_scopes(store, product_id):
    """Saved review drafts reserve a Telegram group for a specific project and account."""
    reserved = set()
    for exp in store.list_namespace("distribution_experiment", match={"product_id": str(product_id)}):
        if exp.get("status") not in {"DRAFT", "APPROVED"}:
            continue
        action = store.get("distribution_action", str(exp.get("action_id"))) or {}
        metadata = action.get("operational_metadata") or {}
        if (
            action.get("status") in {"PREPARED", "APPROVED"}
            and action.get("experiment_id") == exp.get("id")
            and (
                metadata.get("telegram_group_review_only")
                or metadata.get("telegram_group_review_previous_play")
            )
        ):
            reserved.add(
                (
                    metadata.get("customer_project_id"),
                    str(metadata.get("telegram_draft_account_id")),
                    (public_telegram_url(action.get("target_url")) or "").casefold(),
                )
            )
    return reserved


def pending_group_review_opportunities(store, product_id):
    """Map reserved group drafts to opportunities in the saved plan."""
    reserved = pending_group_review_scopes(store, product_id)
    if not reserved:
        return set()
    generation = store.get("distribution_play_generation", str(product_id)) or {}
    mapping = store.get("audience_distribution_map", str(product_id)) or {}
    groups = {
        row["id"]: public_telegram_url(row.get("url"))
        for row in mapping.get("opportunities") or []
        if row.get("kind") == "GROUP" and row.get("platform") == "TELEGRAM"
    }
    result = set()
    for play in generation.get("plays") or []:
        target = groups.get(play.get("opportunity_id"))
        if not target or play.get("action_type") != "STANDALONE_POST" or play.get("status") != "READY":
            continue
        identity = store.get("distribution_identity", str(play.get("selected_identity_id"))) or {}
        profile = identity.get("profile_config") or {}
        scope = (profile.get("customer_project_id"), str(profile.get("telegram_user_id")), target.casefold())
        if scope in reserved:
            result.add(play["opportunity_id"])
    return result
