"""One read-only account binding for customer review and publication stock."""

from app.customer_execution_boundary import is_telegram_group_review_only
from app.customer_telegram_communities import timestamp


def telegram_review_sender(store, project_id, action, connection):
    """Resolve one sender for the list, review dialog and final confirmation."""
    metadata = action.operational_metadata
    pinned_account = metadata.get("telegram_draft_account_id")
    account_id = connection.get("telegram_user_id")
    if (
        connection.get("status") != "ACTIVE" or connection.get("project_id") != str(project_id)
        or type(account_id) is not int or account_id <= 0
    ):
        return "TELEGRAM_ACCOUNT_REQUIRED", None
    if pinned_account is not None and str(pinned_account) != str(account_id):
        return "TELEGRAM_ACCOUNT_CHANGED", None
    if is_telegram_group_review_only(action) or metadata.get("telegram_group_review_previous_play"):
        if not pinned_account:
            return "TELEGRAM_ACCOUNT_UNVERIFIED", None
    else:
        # A comment/reply normally stores its account on the selected distribution
        # identity, not in the group-only draft metadata.
        identity_id = str(action.distribution_identity_id)
        identity = store.get("distribution_identity", identity_id) or {}
        profile = identity.get("profile_config")
        if (
            identity.get("id") != identity_id or identity.get("status") != "ACTIVE"
            or identity.get("platform") != "TELEGRAM" or not isinstance(profile, dict)
            or profile.get("customer_project_id") not in (None, str(project_id))
            or profile.get("publisher_mode") not in (None, "CLIENT_OWNED")
        ):
            return "TELEGRAM_ACCOUNT_UNVERIFIED", None
        user_id = profile.get("telegram_user_id")
        if user_id is not None and str(user_id) != str(account_id):
            return "TELEGRAM_ACCOUNT_CHANGED", None
        if user_id is None and not pinned_account:
            # Legacy unscoped manual actions have no user ID. Only the original
            # uninterrupted connection can be used, never a replacement account.
            since = timestamp(connection.get("connected_at"))
            prepared = timestamp(action.prepared_at)
            if (
                profile.get("customer_project_id") or profile.get("publisher_mode")
                or not since or not prepared or since > prepared
            ):
                return "TELEGRAM_ACCOUNT_UNVERIFIED", None
    username = str(connection.get("username") or "").strip().lstrip("@")
    sender = f"@{username}" if username else str(connection.get("display_name") or "").strip()
    if not sender:
        return "TELEGRAM_ACCOUNT_UNVERIFIED", None
    return None, sender
