"""Telegram formats for an authorised, customer-owned sender in manual review.

Reconcile at the search boundary, before the planner reads identities. No
profile, grant, membership, pool assignment or saved action changes on a GET.
"""

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from app.autonomy_schemas import GrowthMandateView
from app.community_targets import RESTRICTION_NAMESPACE, AccountIdentity
from app.customer_telegram_communities import timestamp
from app.distribution_schemas import CampaignSlotView, DistributionIdentityView
from app.project_profile_assignments import BINDINGS
from app.provider_secret_store import PROVIDER_SECRET_NAMESPACE, TELEGRAM_SESSION_SECRET_PREFIX
from app.telegram_group_draft_scope import group_sender_binding

LEGACY_SCOPE = "CHANNEL_COMMENT_ONLY"
REVIEWED_SCOPE = "REVIEWED_TELEGRAM_COMMUNITIES"
LEGACY_SOURCE = "customer_telegram_first_auto_rollout"
REVIEWED_SOURCE = "customer_telegram_reviewed_sender"
PROJECT = "customer_acquisition_projects"
GRANT = "customer_telegram_automation_authorization"
CONNECTION = "customer_telegram_connection"
MANDATE = "growth_mandate"
IDENTITY = "distribution_identity"
SLOT = "campaign_slot"
FORMATS = ("COMMENT", "REPLY", "STANDALONE_POST")
LEGACY_FORMATS = {"allowed_opportunity_kinds": ["CHANNEL"], "allowed_actions": ["COMMENT"]}


def sender_blocker(store, identity, now):
    if store.get(BINDINGS, identity.key) is not None:
        return "POOL_ACCOUNT_RESERVED"
    for row in store.list_namespace(RESTRICTION_NAMESPACE, match={"account_key": identity.key}):
        reviewed = timestamp(row.get("reviewed_at"))
        if row.get("reason_code") == "ACCOUNT_BANNED" and (
            row.get("status") != "CLEARED" or not reviewed or reviewed > now
        ):
            return "POOL_ACCOUNT_RESTRICTED"
    return None


def has_session(store, connection):
    reference = connection.get("secret_reference")
    if not isinstance(reference, str) or not reference.startswith(TELEGRAM_SESSION_SECRET_PREFIX):
        return False
    secret = store.get(PROVIDER_SECRET_NAMESPACE, reference) or {}
    return secret.get("reference") == reference and bool(secret.get("ciphertext"))


def reviewed_eligibility():
    return {"allowed_opportunity_kinds": ["CHANNEL", "GROUP"], "allowed_actions": list(FORMATS)}


def _review_context(store, project_id, product_id, now):
    key, product = str(project_id), str(product_id)
    project = store.get(PROJECT, key) or {}
    if (
        project.get("id") != key or project.get("product_id") != product
        or project.get("deleted_at") or project.get("archived_at") or project.get("autopilot_pause_reason")
        or project.get("status") in {"PAUSED", "ARCHIVED", "DELETED"}
        or (project.get("channel_preferences") or {}).get("TELEGRAM") != "AUTO"
        or (project.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED"
        or project.get("telegram_review_policy") not in (None, "REQUIRE_APPROVAL")
        or any(not row.get("deleted_at") and row.get("id") != key
               for row in store.list_namespace(PROJECT, match={"product_id": product}))
    ):
        return None
    grant = store.get(GRANT, key) or {}
    account = store.get(CONNECTION, key) or {}
    user = account.get("telegram_user_id")
    authorized = timestamp(grant.get("authorized_at"))
    limit = grant.get("max_publishes_per_day")
    if (
        grant.get("project_id") != key or grant.get("status") != "ENABLED"
        or grant.get("paused_at") or grant.get("revoked_at") or not authorized or authorized > now
        or type(limit) is not int or not 1 <= limit <= 10
        or account.get("project_id") != key or account.get("status") != "ACTIVE"
        or type(user) is not int or user <= 0 or not has_session(store, account)
        or sender_blocker(store, AccountIdentity(user), now)
        or store.get("pool_native_index", f"TELEGRAM:{user}") is not None
        or any(row.get("project_id") != key and row.get("status") == "ACTIVE"
               for row in store.list_namespace(CONNECTION, match={"telegram_user_id": user}))
    ):
        return None
    raw = store.get(MANDATE, product)
    try:
        mandate = GrowthMandateView.model_validate(raw)
    except ValueError:
        return None
    start, end = timestamp(mandate.effective_from), timestamp(mandate.effective_until)
    if (
        mandate.product_id != product_id or mandate.status != "ACTIVE" or not mandate.autonomous_prepare
        or "TELEGRAM" not in mandate.allowed_platforms
        or (start and now < start) or (end and now >= end)
    ):
        return None
    return mandate, account, [
        (PROJECT, key, project, project), (GRANT, key, grant, grant),
        (CONNECTION, key, account, account), (MANDATE, product, raw, raw),
    ]


def _first_assignment(store, project_id, product, account):
    """A fresh workspace connection with no operator assignment or prior sender history."""
    user = account["telegram_user_id"]
    for sender in store.list_namespace(IDENTITY, match={"platform": "TELEGRAM"}):
        config = sender.get("profile_config") or {}
        if config.get("customer_project_id") == str(project_id) or config.get("telegram_user_id") == user:
            return None
    if store.list_namespace(SLOT, match={"product_id": str(product.id), "platform": "TELEGRAM"}):
        return None
    # Both records are inserted together. The deterministic keys also protect a concurrent first run.
    sender = DistributionIdentityView(
        id=uuid5(NAMESPACE_URL, f"partizan:telegram:customer:{user}"),
        platform="TELEGRAM", status="ACTIVE",
        theme=f"Customer-owned Telegram identity for {product.name}"[:160],
        language=product.language, public_positioning="Customer-owned account for community participation.",
        profile_config={
            "publisher_mode": "CLIENT_OWNED", "customer_project_id": str(project_id),
            "telegram_user_id": user, "rollout_scope": REVIEWED_SCOPE,
        },
        eligibility=reviewed_eligibility(),
    )
    slot = CampaignSlotView(
        id=uuid5(NAMESPACE_URL, f"partizan:telegram:assignment:{product.id}"),
        distribution_identity_id=sender.id, platform="TELEGRAM", product_id=product.id, status="ACTIVE",
        metadata={"source": REVIEWED_SOURCE, "customer_project_id": str(project_id)},
    )
    return [
        (IDENTITY, str(sender.id), None, sender.model_dump(mode="json")),
        (SLOT, str(slot.id), None, slot.model_dump(mode="json")),
    ]


def reconcile_reviewed_sender(store, project_id, product, candidate) -> bool:
    """Expand only the original one-comment rollout. An explicit restriction wins."""
    now = datetime.now(UTC)
    context = _review_context(store, project_id, product.id, now)
    if not context or getattr(product, "status", None) != "CONFIRMED":
        return False
    mandate, account, guards = context
    if candidate != mandate or not set(FORMATS).issubset(mandate.allowed_actions):
        return False
    user = account["telegram_user_id"]
    binding = group_sender_binding(store, product.id, project_id, user, now)
    if binding == "ASSIGNMENT_MISSING":
        records = _first_assignment(store, project_id, product, account)
        return bool(records and store.replace_snapshots([*guards, *records]))
    if isinstance(binding, str) or binding.format_blocker != "CHANNEL_COMMENTS_ONLY":
        return False
    sender_id, slot_id = str(binding.identity_id), str(binding.slot_id)
    sender = store.get(IDENTITY, sender_id) or {}
    config = sender.get("profile_config") or {}
    slot = store.get(SLOT, slot_id) or {}
    meta = slot.get("metadata") or {}
    if (
        config.get("rollout_scope") != LEGACY_SCOPE or config.get("telegram_user_id") != user
        or config.get("customer_project_id") != str(project_id)
        or config.get("publisher_mode") != "CLIENT_OWNED" or sender.get("status") != "ACTIVE"
        or sender.get("eligibility") != LEGACY_FORMATS
        or meta.get("source") != LEGACY_SOURCE or meta.get("customer_project_id") != str(project_id)
        or slot.get("distribution_identity_id") != sender_id or slot.get("product_id") != str(product.id)
        or slot.get("status") != "ACTIVE"
    ):
        return False
    updated = {
        **sender, "profile_config": {**config, "rollout_scope": REVIEWED_SCOPE},
        "eligibility": reviewed_eligibility(),
    }
    return store.replace_snapshots([
        *guards, (SLOT, slot_id, slot, slot), (IDENTITY, sender_id, sender, updated),
    ])


def require_reviewed_sender(store, project_id: UUID, product_id: UUID, action, connection) -> bool:
    """Recheck the assigned sender under the account lock, including changes after review."""
    from app.telegram_client_publishing import CustomerTelegramClientPublishError

    sender = store.get(IDENTITY, str(action.distribution_identity_id)) or {}
    if action.distribution_identity_id and not sender:
        raise CustomerTelegramClientPublishError("The Telegram sender is no longer available")
    profile = sender.get("profile_config") or {}
    slot = store.get(SLOT, str(action.campaign_slot_id)) or {}
    assigned = (slot.get("metadata") or {}).get("source") in {LEGACY_SOURCE, REVIEWED_SOURCE}
    if not assigned and profile.get("rollout_scope") != REVIEWED_SCOPE:
        return False
    now = datetime.now(UTC)
    context = _review_context(store, project_id, product_id, now)
    binding = group_sender_binding(
        store, product_id, project_id, connection.get("telegram_user_id"), now,
        action_type=action.action_type,
    )
    if (
        not context or action.action_type not in context[0].allowed_actions or context[1] != connection
        or isinstance(binding, str) or binding.format_blocker
        or binding.identity_id != action.distribution_identity_id
        or binding.slot_id != action.campaign_slot_id
    ):
        raise CustomerTelegramClientPublishError("Telegram sender or review permissions changed")
    return True
