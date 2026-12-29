from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    customer_account_service,
)
from app.customer_autopilot import customer_autopilot_service
from app.customer_channel_schemas import (
    CustomerChannelPreferencesUpdateRequest,
    CustomerChannelView,
)
from app.customer_channels import customer_channel_service
from app.customer_execution_boundary import (
    TELEGRAM_GROUP_REVIEW_NOTICE,
    is_telegram_group_review_only,
    telegram_group_draft_visible,
)
from app.customer_execution_fees import settled_telegram_fees
from app.customer_funnel import (
    CustomerProjectAccessError,
    CustomerProjectNotFoundError,
    customer_funnel_service,
)
from app.customer_telegram_communities import telegram_handle, timestamp
from app.distribution_analytics_service import distribution_analytics_service
from app.distribution_execution_service import distribution_execution_service
from app.distribution_reporting import confirmed_publication_at
from app.meta_ad_feedback import MetaAdFeedback, get_meta_ad_feedback, save_meta_ad_feedback
from app.meta_ad_preview import MetaAdPreview, current_meta_ad_preview, ensure_meta_ad_preview
from app.meta_campaign_delivery import (
    MetaAdDestinationSummary,
    MetaPlacement,
    meta_ad_destination_summary,
    read_meta_placement,
)
from app.runtime_store import get_runtime_store
from app.telegram_channel_review import RECHECK_NOTICE, restored_comment_current
from app.telegram_client_governance import (
    TelegramAutomationAuthorizationRequest,
    TelegramAutomationView,
    TelegramPublishObservationView,
    customer_telegram_governance_service,
)
from app.telegram_client_publishing import (
    CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
    CustomerTelegramClientPublishError,
    TelegramClientPublishReceipt,
    TelegramConnectionView,
    TelegramLoginChallengeView,
    TelegramLoginConfirmRequest,
    TelegramLoginStartRequest,
    TelegramPublishRequest,
    customer_telegram_client_publish_service,
)
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_cadence import GroupDeliveryHistory
from app.telegram_group_delivery import (
    Delivery,
    account_retry_at,
    close_approval,
    group_action,
    may_close,
    record_block,
    review_delivery,
)
from app.telegram_group_draft_scope import (
    GroupReviewBlocker,
    GroupSenderReason,
    group_sender_binding,
    publishable_group_review,
    resolve_group_review,
)
from app.telegram_native_attribution import (
    TelegramNativeAttributionError,
    TelegramNativeAttributionView,
    telegram_native_attribution_service,
)
from app.telegram_opportunity_preflight import telegram_opportunity_preflight_service
from app.telegram_profile_conversion_pack import (
    TelegramProfilePackApplyRequest,
    TelegramProfilePackApprovalRequest,
    TelegramProfilePackCreateRequest,
    TelegramProfilePackError,
    TelegramProfilePackPreview,
    TelegramProfilePackRollbackRequest,
    TelegramProfilePackStatus,
    TelegramProfilePackUpdateRequest,
    TelegramProfilePackView,
    telegram_profile_conversion_pack_service,
)
from app.telegram_profile_learning import (
    TelegramProfileLearningView,
    telegram_profile_learning_service,
)
from app.telegram_publication_language import (
    PUBLICATION_LANGUAGE_NOTICE,
    LanguageBlocker,
    action_language_blocker,
)
from app.telegram_story_publication import (
    TelegramStoryPublicationApprovalRequest,
    TelegramStoryPublicationCreateRequest,
    TelegramStoryPublicationDeleteRequest,
    TelegramStoryPublicationError,
    TelegramStoryPublicationPublishRequest,
    TelegramStoryPublicationView,
    telegram_story_publication_service,
)
from app.telegram_story_signal import (
    TelegramStorySignalAttachRequest,
    TelegramStorySignalError,
    TelegramStorySignalView,
    telegram_story_signal_service,
)

router = APIRouter(tags=["customer-channels"])


def _refresh_autopilot_channel_policy_best_effort(
    project_id: UUID,
    customer_token: str,
) -> None:
    try:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        if project.get("autopilot_pause_reason") != "CUSTOMER":
            customer_autopilot_service.refresh_channel_policy(project_id, customer_token)
    except (KeyError, RuntimeError, ValueError):
        # The Telegram governance mutation remains authoritative and fail-closed.
        # A later channel refresh/reconciliation can rebuild the Growth Mandate.
        return


class CustomerCommunityActionView(BaseModel):
    action_id: UUID
    experiment_id: UUID
    platform: str
    action_type: str
    action_status: str
    experiment_status: str
    publisher_mode: str
    opportunity_title: str
    target_url: str | None = None
    content_text: str | None = None
    context_text: str | None = None
    replies: int | None = 0
    removals: int | None = 0
    last_group_publication_at: datetime | None = None
    delivery_status: str | None = None
    delivery_retry_at: datetime | None = None
    delivery_checked_at: datetime | None = None
    delivery_stars: int | None = None
    review_close_allowed: bool = False
    execution_outcome: str | None = None
    execution_message: str | None = None
    executed_url: str | None = None
    execution_at: datetime | None = None
    prepared_at: datetime | None = None
    observation_state: str | None = None
    observation_checked_at: datetime | None = None
    profile_pack_id: UUID | None = None
    profile_pack_status: str | None = None
    execution_fee_usd: float | None = 0.0
    saved_from_previous_plan: bool = False
    review_archived: bool = False
    review_restored: bool = False
    review_only: bool = False
    review_queue_eligible: bool = False
    review_edit_allowed: bool = False
    review_publish_allowed: bool = False
    review_publish_blocker: str | None = None
    review_blocker_code: (
        GroupReviewBlocker | Literal["PREVIOUS_PLAN", "TELEGRAM_COMMENT_RECHECK"] | LanguageBlocker | None
    ) = None
    review_group_reason: GroupSenderReason | None = None
    review_preview_only: bool = False
    review_destination_title: str | None = None
    review_sender_label: str | None = None
    review_sender_account_id: int | None = None
    review_access_checked_at: datetime | None = None
    review_access_status: str | None = None
    publication_rating_available: bool = False


class TelegramCustomerPublishRequest(BaseModel):
    confirm_publish: bool = False
    confirm_approval: bool = False
    retry: bool = False
    expected_target_url: str | None = None
    expected_content_text: str | None = None
    expected_telegram_user_id: int | None = None


class TelegramCustomerDraftUpdate(BaseModel):
    expected_target_url: str = Field(min_length=1, max_length=4096)
    expected_content_text: str = Field(max_length=12000)
    # null skips this draft. It does not change the community or channel preferences.
    edited_text: str | None = Field(max_length=4000)
    close_without_sending: bool = Field(default=False, strict=True)


def _telegram_review_blocker(project_id: UUID, project: dict, action) -> str | None:
    """Local review readiness only; approval/publisher still enforce their own checks."""
    if action.status.value not in {"PREPARED", "APPROVED"}:
        return "This action is no longer waiting for publication."
    metadata = action.operational_metadata
    if metadata.get("customer_execution_request_id") or metadata.get(
        "customer_publish_confirmation_required"
    ):
        return "This action needs the separate execution-request review."
    if action.action_type.value not in {"COMMENT", "REPLY", "STANDALONE_POST"}:
        return "This action cannot be published from community review."
    modes = project.get("channel_publisher_modes") or {}
    if modes.get("TELEGRAM") != "CLIENT_OWNED":
        return "Choose Use my account in Telegram settings to publish this comment."
    if customer_telegram_client_publish_service.readiness_blocker():
        return "Telegram publishing is currently unavailable. Your draft is saved."
    if not customer_telegram_client_publish_service.is_connected(project_id):
        return "Connect your Telegram account in channel settings to publish."
    return None


def _session_cookie(
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> str | None:
    return session_token


def _project_token(session_token: str | None, project_id: UUID) -> str:
    try:
        _, customer_token = customer_account_service.project_access(
            session_token=session_token,
            project_id=project_id,
        )
        return customer_token
    except CustomerAccountAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except CustomerProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Customer project not found") from exc
    except CustomerProjectAccessError as exc:
        raise HTTPException(status_code=403, detail="This project does not belong to this account") from exc


def _group_review_action(action) -> bool:
    return action.platform.value == "TELEGRAM" and (
        action.action_type.value == "STANDALONE_POST"
        or (action.action_type.value == "REPLY" and (
            is_telegram_group_review_only(action)
            or bool(action.operational_metadata.get("telegram_group_review_previous_play"))
        ))
    )


def _saved_group_title(action, metadata, rows, store, play_title: str | None) -> str | None:
    handle = telegram_handle(action.target_url)
    if not handle:
        return None
    # Preserve the draft's original title if a Telegram username changes owners.
    entity_id = metadata.get("telegram_draft_entity_id")
    opportunity_id = getattr(action, "opportunity_id", None)
    saved = (
        (store.get("audience_distribution_opportunity", str(opportunity_id)) or {}) if opportunity_id else {}
    )
    saved_entity = (saved.get("metadata") or {}).get("telegram_entity_id")
    if telegram_handle(saved.get("url")) != handle or (
        entity_id is not None and str(saved_entity) != str(entity_id)
    ):
        saved = {}
    if entity_id is None:
        entity_id = (saved.get("metadata") or {}).get("telegram_entity_id")
    matches = [
        row for row in rows
        if telegram_handle(row.get("url")) == handle
        and (entity_id is None or str(
            (row.get("native_snapshot") or row.get("metadata") or {}).get("telegram_entity_id")
        ) == str(entity_id))
    ]
    for candidate in (matches[0].get("title") if len(matches) == 1 else None, saved.get("title"), play_title):
        title = str(candidate or "").strip()
        if title and not telegram_handle(title):
            return title[:300]
    return f"@{handle}"


def _telegram_review_sender(store, project_id, action, connection):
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


def _group_review_access(store, project_id, action, connection, now):
    """The latest account-specific observation does not authorize sending a draft."""
    handle = telegram_handle(action.target_url)
    if not handle:
        return None, None
    memory = TelegramCommunityRestrictionMemory(store)
    access = memory.latest_access(project_id, handle) or {}
    checked_at = timestamp(access.get("checked_at"))
    connected_at = timestamp(connection.get("connected_at"))
    account_key = memory.account_key_from_user_id(connection["telegram_user_id"])
    if not (
        access.get("project_id") == str(project_id)
        and access.get("community_handle") == handle
        and access.get("publisher_account_key") == account_key
        and checked_at and connected_at and connected_at <= checked_at <= now
    ):
        return None, None
    return access.get("status"), checked_at


def _community_actions(project_id: UUID, customer_token: str) -> list[CustomerCommunityActionView]:
    try:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    product_id_raw = project.get("product_id")
    if not product_id_raw:
        return []
    try:
        product_id = UUID(str(product_id_raw))
    except ValueError:
        return []
    try:
        analytics_items = distribution_analytics_service.product_analytics(product_id).experiments
    except (KeyError, ValueError):
        analytics_items = []

    # Analytics requires a current play. Discovery may replace that play without
    # deleting the saved action: history must not silently lose its exact text.
    entries = [(item.action, item.experiment, item) for item in analytics_items]
    covered = {experiment.id for _, experiment, _ in entries}
    for experiment in distribution_execution_service.list_experiments(product_id):
        if experiment.id in covered:
            continue
        try:
            action = distribution_execution_service.get_action(experiment.action_id)
        except KeyError:
            continue
        if action.experiment_id != experiment.id or action.opportunity_id != experiment.opportunity_id:
            continue
        entries.append((action, experiment, None))

    store = get_runtime_store()
    now = datetime.now(UTC)
    fees = settled_telegram_fees(store, project_id, now)
    has_group_action = any(_group_review_action(action) for action, _, _ in entries)
    saved_groups = [
        row for row in TelegramCommunityRegistry(store).list_for_product(product_id)
        if row.get("kind") == "GROUP"
    ] if has_group_action else []
    connection = store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id)) or {}
    group_history = GroupDeliveryHistory(store, project_id, product_id, now=now, entries=entries)
    account_retry = account_retry_at(store, connection, now) if any(
        group_action(a) and a.status in {"APPROVED", "PREPARED"} for a, _, _ in entries
    ) else None
    sender_bindings = {}
    result: list[CustomerCommunityActionView] = []
    for action, experiment, item in entries:
        platform = action.platform.value
        metadata = getattr(action, "operational_metadata", {})
        if platform not in {"TELEGRAM", "REDDIT"} or not telegram_group_draft_visible(metadata, project_id):
            continue
        review_only = is_telegram_group_review_only(action)
        archived = (
            review_only and _group_review_action(action)
            and metadata.get("telegram_group_review_archived") is True
            and action.status.value == "SKIPPED" and experiment.status.value == "CANCELLED"
        )

        execution_outcome = None
        execution_message = None
        executed_url = None
        execution_at = None
        observation_state = None
        observation_checked_at = None
        profile_pack_id = None
        profile_pack_status = None
        review_blocker = blocker_code = None
        group_review = group_reason = None
        pending = action.status.value in {"PREPARED", "APPROVED"}
        if platform == "TELEGRAM":
            review_blocker = _telegram_review_blocker(project_id, project, action)
            if pending and (review_only or metadata.get("telegram_group_review_previous_play")):
                group_review = resolve_group_review(store, product_id, project_id, action)
                blocker_code = group_review.blocker
                if blocker_code:
                    review_blocker = TELEGRAM_GROUP_REVIEW_NOTICE
            if archived:
                blocker_code = "PREVIOUS_PLAN"
                review_blocker = "The group conversation changed. This draft is saved for reference only."
            elif item is None and not review_only:
                blocker_code = "PREVIOUS_PLAN" if pending else None
                review_blocker = (
                    "This saved action belongs to a previous plan. Its text is available for "
                    "review; prepare a new comment for the current opportunity before sending."
                )
            receipt = customer_telegram_client_publish_service.get_receipt(action.id)
            if receipt is not None:
                execution_outcome = receipt.outcome.value
                execution_message = receipt.message
                executed_url = str(receipt.executed_url) if receipt.executed_url else None
                execution_at = receipt.published_at or receipt.created_at
            try:
                observation = customer_telegram_governance_service.get_observation_internal(
                    project_id,
                    action.id,
                )
            except CustomerTelegramClientPublishError:
                observation = None
            if observation is not None:
                observation_state = observation.latest.state.value
                observation_checked_at = observation.latest.checked_at
            try:
                profile_pack = telegram_profile_conversion_pack_service.for_action(
                    project_id,
                    customer_token,
                    action.id,
                )
            except TelegramProfilePackError:
                profile_pack = None
            if profile_pack is not None:
                profile_pack_id = profile_pack.id
                profile_pack_status = profile_pack.status.value
                if profile_pack.status != TelegramProfilePackStatus.APPLIED and review_blocker is None:
                    review_blocker = "Apply the reviewed Telegram profile before publishing."

        published = confirmed_publication_at(
            get_runtime_store(), action.id, platform, action.status.value,
            getattr(action, "executed_at", None),
        )
        # Receipt persistence can precede a crash during the separate action update.
        # Project the confirmed delivery without changing history or offering another send.
        delivered = bool(
            pending and group_action(action) and receipt and receipt.action_id == action.id
            and receipt.outcome == "EXECUTED" and published and published <= now
        )
        if delivered:
            pending = False
            review_blocker = "Telegram already confirmed this publication."
        eligible = (
            pending and (item is not None or review_only)
            and not metadata.get("customer_execution_request_id")
            and not metadata.get("customer_publish_confirmation_required")
        )
        destination_title = sender = checked_at = access_status = None
        if (
            platform == "TELEGRAM" and eligible
            and action.action_type.value in {"COMMENT", "REPLY", "STANDALONE_POST"}
            and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        ):
            sender_blocker, sender = _telegram_review_sender(store, project_id, action, connection)
            if sender_blocker:
                blocker_code = sender_blocker
                review_blocker = review_blocker or "The Telegram sender could not be verified for this draft."
        if _group_review_action(action):
            # Explain an existing blocker only for the verified sender. Blocked
            # plays have no selected identity to use for this lookup.
            if sender and blocker_code == "GROUP_IDENTITY_REQUIRED" and group_review:
                kind = action.action_type.value
                if kind not in sender_bindings:
                    sender_bindings[kind] = group_sender_binding(
                        store, product_id, project_id, connection["telegram_user_id"], now,
                        action_type=kind,
                    )
                group_reason = group_review.sender_reason(sender_bindings[kind])
            destination_title = _saved_group_title(
                action, metadata, saved_groups, store, item.play.opportunity_title if item else None,
            )
            if sender and blocker_code not in {"GROUP_TARGET_CHANGED", "GROUP_TARGET_UNVERIFIED"}:
                access_status, checked_at = _group_review_access(
                    store, project_id, action, connection, now,
                )
        if platform == "TELEGRAM" and eligible and review_blocker is None:
            if not restored_comment_current(store, project_id, product_id, action):
                blocker_code = "TELEGRAM_COMMENT_RECHECK"
                review_blocker = RECHECK_NOTICE
            elif language_issue := action_language_blocker(store, product_id, action):
                blocker_code = language_issue
                review_blocker = PUBLICATION_LANGUAGE_NOTICE
        delivery = Delivery()
        close_allowed = False
        last_group_publication = None
        if group_action(action) and (pending or receipt or metadata.get("closed_unsent_at")):
            group = group_history.status(action) if pending else None
            if group:
                last_group_publication = group.last_sent_at
            delivery = review_delivery(
                store, project_id, action, receipt, connection=connection, now=now, group=group,
                retry_at=account_retry, current=bool(eligible and sender),
            )
            if (not review_blocker and delivery.status == "COOLDOWN"
                    and account_retry and delivery.retry_at == account_retry and eligible):
                review_blocker = (
                    f"Wait 90 minutes between messages from this Telegram account. "
                    f"Try after {account_retry:%d %b %H:%M:%S} UTC"
                )
            review_blocker = review_blocker or delivery.blocker
            if pending and receipt and (receipt.outcome == "EXECUTED" or receipt.action_id != action.id):
                delivery = Delivery("DELIVERY_UNKNOWN", receipt.created_at)
                review_blocker = delivery.blocker
                execution_outcome, executed_url = "UNKNOWN", None
            if delivery.status in {"WRITE_FORBIDDEN", "PAID_MESSAGE_REQUIRED", "MESSAGE_PRICE_UNKNOWN"}:
                access_status = None
            if receipt and receipt.outcome != "EXECUTED":
                review_blocker = review_blocker or "Review the recorded delivery before trying again."
            close_allowed = (
                profile_pack_id is None and not review_only and delivery.status != "DELIVERY_UNKNOWN"
                and may_close(action, experiment, project, project_id, receipt)
                and _telegram_review_sender(store, project_id, action, connection)[0] is None
            )
        result.append(
            CustomerCommunityActionView(
                last_group_publication_at=last_group_publication,
                delivery_status=delivery.status,
                delivery_stars=delivery.stars,
                delivery_retry_at=delivery.retry_at,
                delivery_checked_at=delivery.checked_at,
                review_close_allowed=close_allowed,
                action_id=action.id,
                experiment_id=experiment.id,
                platform=platform,
                action_type=action.action_type.value,
                action_status="EXECUTED" if delivered else action.status.value,
                experiment_status=experiment.status.value,
                publisher_mode=(
                    item.publisher_mode if item else
                    distribution_analytics_service._publisher_mode(action)
                ).value,
                opportunity_title=(
                    item.play.opportunity_title if item else
                    str(action.target_url) if review_only and action.target_url
                    else f"{platform.title()} saved action"
                ),
                target_url=(str(action.target_url) if action.target_url else None),
                content_text=action.content_text,
                context_text=(getattr(action, "content_payload", {}) or {}).get("context_text"),
                replies=item.replies if item else None,
                removals=item.removals if item else None,
                execution_outcome=execution_outcome,
                execution_message=execution_message,
                executed_url=executed_url,
                execution_at=execution_at,
                prepared_at=getattr(action, "prepared_at", None),
                observation_state=observation_state,
                observation_checked_at=observation_checked_at,
                profile_pack_id=profile_pack_id,
                profile_pack_status=profile_pack_status,
                execution_fee_usd=fees.get(
                    (str(action.id), str(experiment.id)),
                    float(item.costs.execution_fee) if item else None,
                ),
                saved_from_previous_plan=archived or (pending and item is None and not review_only),
                review_archived=archived,
                review_restored=eligible and bool(
                    metadata.get("telegram_comment_previous_play")
                    or metadata.get("telegram_group_original_identity")
                ),
                review_only=review_only,
                review_queue_eligible=eligible,
                review_edit_allowed=(
                    eligible and platform == "TELEGRAM" and delivery.status != "DELIVERY_UNKNOWN"
                    and action.status.value == "PREPARED"
                    and metadata.get("customer_exact_content_locked") is not True
                    and profile_pack_id is None and bool(action.target_url)
                ),
                review_publish_allowed=bool(sender and review_blocker is None),
                review_publish_blocker=review_blocker,
                review_blocker_code=blocker_code,
                review_group_reason=group_reason,
                review_preview_only=review_only and group_reason in {
                    "CHANNEL_COMMENTS_ONLY", "GROUP_FORMAT_NOT_ALLOWED",
                },
                review_destination_title=destination_title,
                review_sender_label=sender,
                review_sender_account_id=connection.get("telegram_user_id") if sender else None,
                review_access_checked_at=checked_at,
                review_access_status=access_status,
                publication_rating_available=bool(
                    published and published <= datetime.now(UTC) and (action.content_text or "").strip()
                ),
            )
        )
    return result


@router.get(
    "/customer/workspace/{project_id}/channels",
    response_model=list[CustomerChannelView],
)
def get_customer_channel_controls(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> list[CustomerChannelView]:
    customer_token = _project_token(session_token, project_id)
    try:
        return customer_channel_service.list(project_id, customer_token)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


_META_AD_PREVIEW = "/customer/workspace/{project_id}/meta/ad-preview"


class CustomerMetaAdPreview(MetaAdPreview):
    feedback: str | None = None
    placement: MetaPlacement | None = None
    destination_summary: MetaAdDestinationSummary | None = None


def _preview_project(
    project_id: UUID, session_token: Annotated[str | None, Depends(_session_cookie)]
) -> dict:
    token = _project_token(session_token, project_id)
    project = customer_funnel_service.get_project_payload(project_id, token)
    if project.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Customer project not found")
    return project


def _with_ad_feedback(preview: MetaAdPreview, project: dict) -> CustomerMetaAdPreview:
    return CustomerMetaAdPreview(
        **preview.model_dump(),
        feedback=get_meta_ad_feedback(preview.project_id, preview.product_id, preview.version),
        placement=read_meta_placement(project),
        destination_summary=meta_ad_destination_summary(preview.destination_url),
    )


@router.get(_META_AD_PREVIEW)
def get_customer_meta_ad_preview(
    project: Annotated[dict, Depends(_preview_project)],
) -> CustomerMetaAdPreview | None:
    preview = current_meta_ad_preview(project)
    return _with_ad_feedback(preview, project) if preview else None


@router.post(_META_AD_PREVIEW)
def prepare_customer_meta_ad_preview(
    project: Annotated[dict, Depends(_preview_project)],
) -> CustomerMetaAdPreview:
    try:
        return _with_ad_feedback(ensure_meta_ad_preview(project), project)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(_META_AD_PREVIEW + "/feedback")
def save_customer_meta_ad_feedback(
    payload: MetaAdFeedback,
    project: Annotated[dict, Depends(_preview_project)],
) -> MetaAdFeedback:
    preview = current_meta_ad_preview(project)
    if not preview or preview.version != payload.version:
        raise HTTPException(status_code=409, detail="The ad draft has changed. Reopen the current preview.")
    try:
        save_meta_ad_feedback(preview.project_id, preview.product_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return payload


@router.get(
    "/customer/workspace/{project_id}/community-actions",
    response_model=list[CustomerCommunityActionView],
)
def get_customer_community_actions(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> list[CustomerCommunityActionView]:
    customer_token = _project_token(session_token, project_id)
    return _community_actions(project_id, customer_token)


@router.put(
    "/customer/workspace/{project_id}/channels",
    response_model=list[CustomerChannelView],
)
def update_customer_channel_controls(
    project_id: UUID,
    payload: CustomerChannelPreferencesUpdateRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> list[CustomerChannelView]:
    customer_token = _project_token(session_token, project_id)
    try:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        manually_paused = project.get("autopilot_pause_reason") == "CUSTOMER"
        channels = customer_channel_service.update(project_id, customer_token, payload)
        # Preparing a Meta draft cannot authorize an execution mandate. Refresh only
        # when this change also affects an existing execution policy.
        previous_meta_mode = (project.get("channel_preferences") or {}).get("INSTAGRAM")
        policy_changed = any(
            item.publisher_mode is not None
            or (
                item.mode is not None
                and (
                    item.platform.value != "INSTAGRAM" or item.mode == "AUTO" or previous_meta_mode == "AUTO"
                )
            )
            for item in payload.channels
        )
        if policy_changed and not manually_paused:
            customer_autopilot_service.refresh_channel_policy(project_id, customer_token)
            return customer_channel_service.list(project_id, customer_token)
        return channels
    except (CustomerProjectNotFoundError, CustomerProjectAccessError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/connection",
    response_model=TelegramConnectionView,
)
def get_customer_telegram_connection(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramConnectionView:
    customer_token = _project_token(session_token, project_id)
    try:
        return customer_telegram_client_publish_service.connection(project_id, customer_token)
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/connection/start",
    response_model=TelegramLoginChallengeView,
)
async def start_customer_telegram_connection(
    project_id: UUID,
    payload: TelegramLoginStartRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramLoginChallengeView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await customer_telegram_client_publish_service.begin_login(
            project_id,
            customer_token,
            payload,
        )
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Telegram connection failed safely ({type(exc).__name__})",
        ) from None


@router.post(
    "/customer/workspace/{project_id}/telegram/connection/confirm",
    response_model=TelegramConnectionView | TelegramLoginChallengeView,
)
async def confirm_customer_telegram_connection(
    project_id: UUID,
    payload: TelegramLoginConfirmRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramConnectionView | TelegramLoginChallengeView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await customer_telegram_client_publish_service.complete_login(
            project_id,
            customer_token,
            payload,
        )
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Telegram connection failed safely ({type(exc).__name__})",
        ) from None


@router.delete(
    "/customer/workspace/{project_id}/telegram/connection",
    response_model=TelegramConnectionView,
)
def disconnect_customer_telegram_connection(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramConnectionView:
    customer_token = _project_token(session_token, project_id)
    try:
        result = customer_telegram_client_publish_service.disconnect(project_id, customer_token)
        customer_telegram_governance_service.revoke_automation(project_id, customer_token)
        _refresh_autopilot_channel_policy_best_effort(project_id, customer_token)
        return result
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs",
    response_model=list[TelegramProfilePackView],
)
def list_customer_telegram_profile_packs(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> list[TelegramProfilePackView]:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_conversion_pack_service.list(project_id, customer_token)
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs",
    response_model=TelegramProfilePackView,
    status_code=201,
)
def create_customer_telegram_profile_pack(
    project_id: UUID,
    payload: TelegramProfilePackCreateRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_conversion_pack_service.create(
            project_id,
            customer_token,
            payload,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}",
    response_model=TelegramProfilePackView,
)
def get_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_conversion_pack_service.get(
            project_id,
            customer_token,
            pack_id,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}",
    response_model=TelegramProfilePackView,
)
def update_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    payload: TelegramProfilePackUpdateRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_conversion_pack_service.update_draft(
            project_id,
            customer_token,
            pack_id,
            payload,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/preview",
    response_model=TelegramProfilePackPreview,
)
async def preview_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackPreview:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_profile_conversion_pack_service.preview(
            project_id,
            customer_token,
            pack_id,
        )
    except (TelegramProfilePackError, CustomerTelegramClientPublishError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/avatar",
)
def get_customer_telegram_profile_pack_avatar(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> Response:
    customer_token = _project_token(session_token, project_id)
    try:
        content, mime_type, _ = telegram_profile_conversion_pack_service.avatar_bytes(
            project_id,
            customer_token,
            pack_id,
        )
        return Response(content=content, media_type=mime_type)
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/approve",
    response_model=TelegramProfilePackView,
)
def approve_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    payload: TelegramProfilePackApprovalRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_conversion_pack_service.approve(
            project_id,
            customer_token,
            pack_id,
            payload,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/apply",
    response_model=TelegramProfilePackView,
)
async def apply_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    payload: TelegramProfilePackApplyRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_profile_conversion_pack_service.apply(
            project_id,
            customer_token,
            pack_id,
            payload,
        )
    except (TelegramProfilePackError, CustomerTelegramClientPublishError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/rollback",
    response_model=TelegramProfilePackView,
)
async def rollback_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    payload: TelegramProfilePackRollbackRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_profile_conversion_pack_service.rollback(
            project_id,
            customer_token,
            pack_id,
            payload,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}",
    response_model=TelegramProfilePackView,
)
def archive_customer_telegram_profile_pack(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfilePackView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_conversion_pack_service.archive(
            project_id,
            customer_token,
            pack_id,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/native-attribution/provision",
    response_model=TelegramNativeAttributionView,
)
async def provision_customer_telegram_native_attribution(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramNativeAttributionView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_native_attribution_service.provision_channel_invite(
            project_id,
            customer_token,
            pack_id,
        )
    except (
        TelegramNativeAttributionError,
        TelegramProfilePackError,
        CustomerTelegramClientPublishError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/native-attribution/provision-bot",
    response_model=TelegramNativeAttributionView,
)
async def provision_customer_telegram_bot_start_attribution(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramNativeAttributionView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_native_attribution_service.provision_bot_start(
            project_id,
            customer_token,
            pack_id,
        )
    except (
        TelegramNativeAttributionError,
        TelegramProfilePackError,
        CustomerTelegramClientPublishError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/native-attribution",
    response_model=TelegramNativeAttributionView,
)
def get_customer_telegram_native_attribution(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramNativeAttributionView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_native_attribution_service.get(
            project_id,
            customer_token,
            pack_id,
        )
    except (TelegramNativeAttributionError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/native-attribution/sync",
    response_model=TelegramNativeAttributionView,
)
async def sync_customer_telegram_native_attribution(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramNativeAttributionView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_native_attribution_service.sync(
            project_id,
            customer_token,
            pack_id,
        )
    except (
        TelegramNativeAttributionError,
        TelegramProfilePackError,
        CustomerTelegramClientPublishError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-learning",
    response_model=TelegramProfileLearningView,
)
def get_customer_telegram_profile_learning(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramProfileLearningView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_profile_learning_service.overview(project_id, customer_token)
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/story-publications",
    response_model=list[TelegramStoryPublicationView],
)
def list_customer_telegram_stories(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
):
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_story_publication_service.list_for_pack(project_id, customer_token, pack_id)
    except (TelegramProfilePackError, TelegramStoryPublicationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/story-publications",
    response_model=TelegramStoryPublicationView,
    status_code=201,
)
def create_customer_telegram_story_publication(
    project_id: UUID,
    pack_id: UUID,
    payload: TelegramStoryPublicationCreateRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStoryPublicationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_story_publication_service.create(
            project_id,
            customer_token,
            pack_id,
            payload,
        )
    except (TelegramStoryPublicationError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/story-publications/{publication_id}",
    response_model=TelegramStoryPublicationView,
)
def get_customer_telegram_story_publication(
    project_id: UUID,
    publication_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStoryPublicationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_story_publication_service.get(
            project_id,
            customer_token,
            publication_id,
        )
    except (TelegramStoryPublicationError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/story-publications/{publication_id}/image",
)
def get_customer_telegram_story_publication_image(
    project_id: UUID,
    publication_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> Response:
    customer_token = _project_token(session_token, project_id)
    try:
        content, mime_type, _ = telegram_story_publication_service.image_bytes(
            project_id,
            customer_token,
            publication_id,
        )
        return Response(content=content, media_type=mime_type)
    except (TelegramStoryPublicationError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/story-publications/{publication_id}/approve",
    response_model=TelegramStoryPublicationView,
)
def approve_customer_telegram_story_publication(
    project_id: UUID,
    publication_id: UUID,
    payload: TelegramStoryPublicationApprovalRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStoryPublicationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_story_publication_service.approve(
            project_id,
            customer_token,
            publication_id,
            payload,
        )
    except (TelegramStoryPublicationError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/story-publications/{publication_id}/publish",
    response_model=TelegramStoryPublicationView,
)
async def publish_customer_telegram_story(
    project_id: UUID,
    publication_id: UUID,
    payload: TelegramStoryPublicationPublishRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStoryPublicationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_story_publication_service.publish(
            project_id,
            customer_token,
            publication_id,
            payload,
        )
    except (
        TelegramStoryPublicationError,
        TelegramProfilePackError,
        CustomerTelegramClientPublishError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/story-publications/{publication_id}/observe",
    response_model=TelegramStoryPublicationView,
)
async def observe_customer_telegram_story(
    project_id: UUID,
    publication_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStoryPublicationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_story_publication_service.observe(
            project_id,
            customer_token,
            publication_id,
        )
    except (
        TelegramStoryPublicationError,
        TelegramProfilePackError,
        CustomerTelegramClientPublishError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/story-publications/{publication_id}/delete",
    response_model=TelegramStoryPublicationView,
)
async def delete_customer_telegram_story(
    project_id: UUID,
    publication_id: UUID,
    payload: TelegramStoryPublicationDeleteRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStoryPublicationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await telegram_story_publication_service.delete(
            project_id,
            customer_token,
            publication_id,
            payload,
        )
    except (
        TelegramStoryPublicationError,
        TelegramProfilePackError,
        CustomerTelegramClientPublishError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/story-signal",
    response_model=TelegramStorySignalView,
)
def attach_customer_telegram_story_signal(
    project_id: UUID,
    pack_id: UUID,
    payload: TelegramStorySignalAttachRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStorySignalView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_story_signal_service.attach(
            project_id,
            customer_token,
            pack_id,
            payload,
        )
    except (TelegramStorySignalError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/profile-packs/{pack_id}/story-signal",
    response_model=TelegramStorySignalView,
)
def get_customer_telegram_story_signal(
    project_id: UUID,
    pack_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramStorySignalView:
    customer_token = _project_token(session_token, project_id)
    try:
        return telegram_story_signal_service.get(
            project_id,
            customer_token,
            pack_id,
        )
    except (TelegramStorySignalError, TelegramProfilePackError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/automation",
    response_model=TelegramAutomationView,
)
def get_customer_telegram_automation(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramAutomationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return customer_telegram_governance_service.automation_status(project_id, customer_token)
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put(
    "/customer/workspace/{project_id}/telegram/automation",
    response_model=TelegramAutomationView,
)
def authorize_customer_telegram_automation(
    project_id: UUID,
    payload: TelegramAutomationAuthorizationRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramAutomationView:
    customer_token = _project_token(session_token, project_id)
    try:
        result = customer_telegram_governance_service.authorize_automation(
            project_id,
            customer_token,
            payload,
        )
        _refresh_autopilot_channel_policy_best_effort(project_id, customer_token)
        return result
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete(
    "/customer/workspace/{project_id}/telegram/automation/joins",
    response_model=TelegramAutomationView,
)
def disable_customer_telegram_joins(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramAutomationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return customer_telegram_governance_service.disable_community_joins(project_id, customer_token)
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/automation/pause",
    response_model=TelegramAutomationView,
)
def pause_customer_telegram_automation(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramAutomationView:
    customer_token = _project_token(session_token, project_id)
    try:
        result = customer_telegram_governance_service.pause_automation(
            project_id,
            customer_token,
        )
        _refresh_autopilot_channel_policy_best_effort(project_id, customer_token)
        return result
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete(
    "/customer/workspace/{project_id}/telegram/automation",
    response_model=TelegramAutomationView,
)
def revoke_customer_telegram_automation(
    project_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramAutomationView:
    customer_token = _project_token(session_token, project_id)
    try:
        result = customer_telegram_governance_service.revoke_automation(
            project_id,
            customer_token,
        )
        _refresh_autopilot_channel_policy_best_effort(project_id, customer_token)
        return result
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.patch(
    "/customer/workspace/{project_id}/telegram/actions/{action_id}/draft",
)
def update_customer_telegram_draft(
    project_id: UUID,
    action_id: UUID,
    payload: TelegramCustomerDraftUpdate,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> dict[str, str]:
    customer_token = _project_token(session_token, project_id)
    reviewed = next(
        (item for item in _community_actions(project_id, customer_token) if item.action_id == action_id),
        None,
    )
    if payload.close_without_sending:
        if reviewed is None or not reviewed.review_close_allowed or payload.edited_text is not None:
            raise HTTPException(status_code=409, detail="This approval cannot be closed.")
        try:
            close_approval(
                get_runtime_store(), project_id, action_id, payload, sender_check=_telegram_review_sender,
            )
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "SKIPPED"}
    if reviewed is None or not reviewed.review_edit_allowed:
        raise HTTPException(status_code=409, detail="This draft is no longer editable")
    try:
        updated = distribution_execution_service.update_customer_telegram_draft(
            action_id,
            expected_target_url=payload.expected_target_url,
            expected_content_text=payload.expected_content_text,
            edited_text=payload.edited_text,
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": updated.status.value}


@router.post(
    "/customer/workspace/{project_id}/telegram/actions/{action_id}/publish",
    response_model=TelegramClientPublishReceipt,
)
async def publish_customer_telegram_action(
    project_id: UUID,
    action_id: UUID,
    payload: TelegramCustomerPublishRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramClientPublishReceipt:
    customer_token = _project_token(session_token, project_id)
    if not payload.confirm_publish:
        raise HTTPException(status_code=409, detail="Explicit publish confirmation is required")
    try:
        action = distribution_execution_service.get_action(action_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Telegram action not found") from exc
    if is_telegram_group_review_only(action):
        if not telegram_group_draft_visible(action.operational_metadata, project_id):
            raise HTTPException(status_code=404, detail="Telegram action not found")
        if action.operational_metadata.get("telegram_group_review_archived"):
            raise HTTPException(status_code=409, detail="This saved group draft cannot be published.")
    reviewed = next(
        (item for item in _community_actions(project_id, customer_token) if item.action_id == action_id),
        None,
    )
    try:
        profile_pack = telegram_profile_conversion_pack_service.for_action(
            project_id,
            customer_token,
            action_id,
        )
    except TelegramProfilePackError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if profile_pack is not None and profile_pack.status != TelegramProfilePackStatus.APPLIED:
        raise HTTPException(
            status_code=409,
            detail="Apply the reviewed Telegram profile pack before publishing this action",
        )
    if (
        reviewed is None
        or payload.expected_target_url is None
        or payload.expected_content_text is None
        or payload.expected_target_url != str(reviewed.target_url or "")
        or payload.expected_content_text != str(reviewed.content_text or "")
    ):
        raise HTTPException(
            status_code=409,
            detail="Reviewed Telegram action changed; refresh and review it again",
        )
    if payload.expected_telegram_user_id is not None:
        try:
            connected = customer_telegram_client_publish_service.connection(project_id, customer_token)
        except CustomerTelegramClientPublishError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if connected.telegram_user_id != payload.expected_telegram_user_id or (
            reviewed.review_sender_account_id is not None
            and reviewed.review_sender_account_id != payload.expected_telegram_user_id
        ):
            raise HTTPException(
                status_code=409, detail="The connected Telegram account changed; review the message again"
            )
    # A refused check is not a publish attempt. Keep the last reason even if a
    # later search swaps out this play. Never persist free-form provider content.
    refused = Delivery(reviewed.delivery_status, retry_at=reviewed.delivery_retry_at,
                       stars=reviewed.delivery_stars)
    try:
        if reviewed.action_status == "APPROVED" and not reviewed.review_publish_allowed:
            raise CustomerTelegramClientPublishError(
                reviewed.review_publish_blocker or "Refresh and review this draft again"
            )
        if reviewed.action_status == "PREPARED":
            if not payload.confirm_approval:
                raise CustomerTelegramClientPublishError(
                    "Explicit approval of this exact draft is required before publishing"
                )
            if not reviewed.review_publish_allowed:
                raise CustomerTelegramClientPublishError(
                    reviewed.review_publish_blocker or "Refresh and review this draft again"
                )
            # A single explicit customer send authorizes normal policy-checked approval.
            # Never rewrite publisher provenance or enter the operator-request scope.
            if reviewed.review_restored and payload.expected_telegram_user_id is None:
                raise CustomerTelegramClientPublishError(
                    "Confirm the Telegram account for this restored draft."
                )
            if is_telegram_group_review_only(action):
                if payload.expected_telegram_user_id is None:
                    raise CustomerTelegramClientPublishError(
                        "Confirm the account for this saved group draft."
                    )
                reply_scope = None
                if action.action_type.value == "REPLY":
                    experiment = distribution_execution_service.get_experiment(action.experiment_id)
                    match = publishable_group_review(
                        get_runtime_store(), experiment.product_id, project_id, action,
                    )
                    if not match or match[1].telegram_user_id != payload.expected_telegram_user_id:
                        raise CustomerTelegramClientPublishError(TELEGRAM_GROUP_REVIEW_NOTICE)
                    reply_scope = match[1]
                    access = await telegram_opportunity_preflight_service.check_target(
                        project_id, reply_scope.target_url, "GROUP_REPLY", require_latest=True,
                        expected_group_message=(reply_scope.peer_id, action.content_payload["context_text"]),
                    )
                    if (
                        access.action_target_mode != "GROUP_REPLY"
                        or access.handle != telegram_handle(reply_scope.target_url)
                        or access.post_id != action.operational_metadata["telegram_group_message_id"]
                    ):
                        raise CustomerTelegramClientPublishError(
                            "The original group message could not be verified."
                        )
                else:
                    access = await telegram_opportunity_preflight_service.check_target(
                        project_id, payload.expected_target_url, "STANDALONE_POST",
                    )
                if access.status != "READY":
                    reason = getattr(access, "reason", None)
                    if reason in {"PAID_MESSAGE_REQUIRED", "MESSAGE_PRICE_UNKNOWN"}:
                        refused = Delivery(reason, stars=getattr(access, "required_stars", None))
                        raise CustomerTelegramClientPublishError(refused.blocker)
                    if access.status == "NO_WRITE_ACCESS":
                        refused = Delivery("WRITE_FORBIDDEN")
                    raise CustomerTelegramClientPublishError(
                        "The connected account cannot currently post in this group."
                    )
                distribution_execution_service.bind_group_review_for_publish(
                    project_id,
                    action_id,
                    expected_target_url=payload.expected_target_url,
                    expected_content_text=payload.expected_content_text,
                    expected_account_id=payload.expected_telegram_user_id,
                    expected_reply_scope=reply_scope,
                )
            distribution_execution_service.approve(
                action_id,
                expected_target_url=payload.expected_target_url,
                expected_content_text=payload.expected_content_text,
            )
        return await customer_telegram_client_publish_service.publish(
            project_id,
            customer_token,
            action_id,
            TelegramPublishRequest(
                retry=payload.retry,
                expected_telegram_user_id=(
                    payload.expected_telegram_user_id or reviewed.review_sender_account_id
                ),
            ),
        )
    except (CustomerTelegramClientPublishError, ValueError, KeyError) as exc:
        if (group_action(action) and reviewed.review_queue_eligible and not reviewed.execution_outcome
                and (reviewed.action_status == "APPROVED" or payload.confirm_approval)):
            record_block(
                get_runtime_store(), project_id, action, refused.status or "NOT_SENT",
                retry_at=refused.retry_at, stars=refused.stars,
            )
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/automation/actions/{action_id}/publish",
    response_model=TelegramClientPublishReceipt,
)
async def automated_publish_customer_telegram_action(
    project_id: UUID,
    action_id: UUID,
    payload: TelegramPublishRequest,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramClientPublishReceipt:
    customer_token = _project_token(session_token, project_id)
    try:
        return await customer_telegram_governance_service.automated_publish(
            project_id,
            customer_token,
            action_id,
            payload,
        )
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/customer/workspace/{project_id}/telegram/actions/{action_id}/observe",
    response_model=TelegramPublishObservationView,
)
async def observe_customer_telegram_action(
    project_id: UUID,
    action_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramPublishObservationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return await customer_telegram_governance_service.observe_publish(
            project_id,
            customer_token,
            action_id,
        )
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/customer/workspace/{project_id}/telegram/actions/{action_id}/observation",
    response_model=TelegramPublishObservationView,
)
def get_customer_telegram_action_observation(
    project_id: UUID,
    action_id: UUID,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> TelegramPublishObservationView:
    customer_token = _project_token(session_token, project_id)
    try:
        return customer_telegram_governance_service.get_observation(
            project_id,
            customer_token,
            action_id,
        )
    except CustomerTelegramClientPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
