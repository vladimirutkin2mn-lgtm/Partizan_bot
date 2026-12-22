from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4, uuid5

from pydantic import HttpUrl

from app.action_preparation_basis import (
    ACTION_BASIS_NAMESPACE,
    action_basis,
    content_fingerprint,
    record_action_basis,
)
from app.audience_intelligence_service import audience_intelligence_service
from app.config import get_settings
from app.customer_execution_boundary import require_customer_bound_mutation_scope
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_schemas import (
    DistributionActionEditRequest,
    DistributionActionExecutionRequest,
    DistributionExecutionPlanView,
    DistributionExecutionPrepareRequest,
    DistributionExperimentStatus,
    DistributionExperimentView,
)
from app.distribution_play_planner import TACTIC_CATALOG
from app.distribution_play_schemas import (
    DistributionPlayStatus,
    DistributionPlayView,
    DistributionTacticClass,
)
from app.distribution_policy import TELEGRAM_SLOT_REQUIRED, DistributionExecutionPolicy, current_telegram_slot
from app.distribution_schemas import DistributionActionView
from app.distribution_types import (
    DistributionActionStatus,
    DistributionActionType,
    DistributionIdentityStatus,
    DistributionPlatform,
)
from app.meta_preview_binding import MetaPreviewReference, preview_for_meta_action
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ProductProfileView
from app.telegram_group_draft_history import (
    TelegramGroupReviewChanged,
    group_context_marker,
    group_review_changes,
    telegram_group_review_already_handled,
)
from app.telegram_group_draft_scope import (
    TelegramGroupDraftScope,
    current_group_draft_opportunity,
    find_group_draft_scope,
    publishable_group_review,
    ready_group_replacement_scope,
)
from app.telegram_group_format import latest_group_message
from app.telegram_participation_target import saved_channel_post_fingerprint
from app.telegram_processed_targets import telegram_draft_id, telegram_target_peer
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import (
    PUBLICATION_LANGUAGE_NOTICE,
    action_language_allowed,
    comment_language_evidence,
)
from app.telegram_results_links import telegram_results_tracking_destination

DISTRIBUTION_ACTION_NAMESPACE = "distribution_action"
DISTRIBUTION_EXPERIMENT_NAMESPACE = "distribution_experiment"


class DistributionTrackingLinkBuilder:
    def build_destination(
        self,
        base_url: str,
        *,
        product_id: UUID,
        play_id: UUID,
        opportunity_id: UUID,
        action_id: UUID,
        experiment_id: UUID,
        medium: str,
    ) -> str:
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("Tracking destination must be an absolute http(s) URL")
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query.update(
            {
                "utm_source": "partizan",
                "utm_medium": medium.lower(),
                "utm_campaign": str(product_id),
                "utm_content": str(play_id),
                "ptz_opportunity": str(opportunity_id),
                "ptz_action": str(action_id),
                "ptz_experiment": str(experiment_id),
            }
        )
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )

    def build(
        self,
        base_url: str,
        *,
        product_id: UUID,
        play_id: UUID,
        opportunity_id: UUID,
        action_id: UUID,
        experiment_id: UUID,
        medium: str,
    ) -> str:
        destination = self.build_destination(
            base_url,
            product_id=product_id,
            play_id=play_id,
            opportunity_id=opportunity_id,
            action_id=action_id,
            experiment_id=experiment_id,
            medium=medium,
        )
        public_base_url = get_settings().partizan_public_base_url
        if public_base_url is None:
            return destination
        return f"{public_base_url}/r/{experiment_id.hex[:16]}"


class InMemoryDistributionExecutionService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()
        self._actions: dict[UUID, DistributionActionView] = {}
        self._experiments: dict[UUID, DistributionExperimentView] = {}
        self._tracking_builder = DistributionTrackingLinkBuilder()
        self._execution_policy = DistributionExecutionPolicy()

    @staticmethod
    def _group_review_action_id(product_id, play, scope) -> UUID:
        key = f"telegram-group-review:{scope.project_id}:{scope.telegram_user_id}:{play.id}"
        return uuid5(product_id, key)

    def check_telegram_group_review(
        self, product_id: UUID, play: DistributionPlayView, scope: TelegramGroupDraftScope,
    ) -> DistributionExecutionPlanView | None:
        resolve = ready_group_replacement_scope if play.status == "READY" else find_group_draft_scope
        if resolve(self._store, product_id, play) != scope:
            raise TelegramGroupReviewChanged("Telegram group draft eligibility changed")
        action_id = self._group_review_action_id(product_id, play, scope)
        try:
            action = self.get_action(action_id)
        except KeyError:
            if telegram_group_review_already_handled(self._store, play, scope):
                raise TelegramGroupReviewChanged("This group draft has already been handled") from None
            return None
        experiment = self.get_experiment(action.experiment_id)
        metadata = action.operational_metadata
        if (
            metadata.get("telegram_group_review_only") is True
            and metadata.get("customer_project_id") == str(scope.project_id)
            and metadata.get("telegram_draft_account_id") == str(scope.telegram_user_id)
            and str(action.target_url or "").rstrip("/").casefold() == scope.target_url.casefold()
            and experiment.product_id == product_id
            and experiment.distribution_play_id == play.id
            and experiment.opportunity_id == action.opportunity_id == play.opportunity_id
            and experiment.action_id == action.id
            and action.status == DistributionActionStatus.PREPARED
            and experiment.status == DistributionExperimentStatus.DRAFT
        ):
            return DistributionExecutionPlanView(action=action, experiment=experiment)
        raise TelegramGroupReviewChanged("This Telegram group draft is no longer awaiting review")

    def prepare(
        self,
        product: ProductProfileView,
        play: DistributionPlayView,
        payload: DistributionExecutionPrepareRequest,
        *,
        customer_execution_request_id: UUID | None = None,
        voice_profile_version_id: UUID | None = None,
        voice_profile_content_hash: str | None = None,
        publication_rating_references: list[dict[str, str]] | None = None,
        telegram_group_review: TelegramGroupDraftScope | None = None,
        expected_reply_peer_id: int | None = None,
        deduplicate_telegram_draft: bool = False,
    ) -> DistributionExecutionPlanView:
        if telegram_group_review is not None:
            if customer_execution_request_id is not None:
                raise ValueError("An execution request cannot prepare a review-only group draft")
            previous = self.check_telegram_group_review(product.id, play, telegram_group_review)
            if previous is not None:
                return previous
            target = str(payload.target_url or "").rstrip("/").casefold()
            if target != telegram_group_review.target_url.casefold():
                raise TelegramGroupReviewChanged("Telegram group draft target changed")
        elif play.status != DistributionPlayStatus.READY:
            raise ValueError("Only READY DistributionPlay objects can be prepared")
        if play.product_id != product.id:
            raise ValueError("DistributionPlay does not belong to this product")

        opportunity = (
            current_group_draft_opportunity(self._store, product.id, play)
            if telegram_group_review is not None
            else audience_intelligence_service.find_opportunity(play.opportunity_id)
        )
        # A reviewed candidate has no execution identity or sending slot assigned.
        slot = None if telegram_group_review is not None else self.require_active_slot(product.id, play)
        meta_preview = None
        if (
            play.platform == DistributionPlatform.INSTAGRAM
            and play.action_type == DistributionActionType.PAID_CAMPAIGN
        ):
            meta_preview = preview_for_meta_action(self._store, product.id)
        if meta_preview is not None:
            destination_url = str(meta_preview.destination_url)
            if payload.destination_url is not None and payload.destination_url != HttpUrl(destination_url):
                raise ValueError("The paid campaign destination differs from the Meta ad preview")
        else:
            destination_url = self._resolve_destination(product, payload)
        target_url = self._resolve_target(play, opportunity.url, payload.target_url)
        telegram_post = play.platform == DistributionPlatform.TELEGRAM and play.action_type in {
            DistributionActionType.COMMENT, DistributionActionType.REPLY,
        }
        telegram_peer = None
        if telegram_post:
            native_target = canonical_public_post(opportunity.metadata.get("action_target_url"))
            if native_target and native_target == canonical_public_post(target_url):
                telegram_peer = telegram_target_peer(opportunity.metadata)

        single_telegram_draft = (
            deduplicate_telegram_draft and telegram_group_review is None and target_url is not None
            and play.platform == DistributionPlatform.TELEGRAM
            and play.action_type in {
                DistributionActionType.COMMENT, DistributionActionType.REPLY,
                DistributionActionType.STANDALONE_POST,
            }
        )
        if telegram_group_review is not None:
            action_id = self._group_review_action_id(product.id, play, telegram_group_review)
        elif single_telegram_draft:
            action_id = telegram_draft_id(
                self._store, product.id, play.selected_identity_id, play.action_type, target_url,
                telegram_peer,
            )
        else:
            action_id = uuid4()
        experiment_id = uuid4()
        referral_token = experiment_id.hex[:16]
        slot_route = slot.attribution_route if slot and meta_preview is None else None
        tracking_base = self._tracking_base(destination_url, play, slot_route)
        tracking_base, bot_tracking_warning = telegram_results_tracking_destination(
            tracking_base, product.id, referral_token, play.platform.value
        )
        tracking_url = self._tracking_builder.build(
            tracking_base,
            product_id=product.id,
            play_id=play.id,
            opportunity_id=play.opportunity_id,
            action_id=action_id,
            experiment_id=experiment_id,
            medium=play.tactic_class.value,
        )

        content_payload = {
            "context_text": payload.context_text,
            "hypothesis": play.hypothesis,
            "execution_steps": play.execution_steps,
            "success_metric": play.success_metric,
            "disclosure_included": payload.disclosure_included,
            "ai_disclosure_included": payload.ai_disclosure_included,
            "community_policy_constraints_confirmed": (
                payload.community_policy_constraints_confirmed
            ),
        }
        if payload.title is not None:
            content_payload["title"] = payload.title.strip()
        if payload.conversion_mechanism is not None:
            content_payload["conversion_mechanism"] = payload.conversion_mechanism.strip()
        if payload.draft_variant is not None:
            content_payload["draft_variant"] = payload.draft_variant.strip()
        if payload.expected_user_next_step is not None:
            content_payload["expected_user_next_step"] = payload.expected_user_next_step.strip()
        if payload.creative_plan is not None:
            content_payload["creative_plan"] = payload.creative_plan.model_dump(mode="json")
        if publication_rating_references:
            content_payload["publication_rating_references"] = publication_rating_references
        if voice_profile_version_id is not None:
            if not voice_profile_content_hash or len(voice_profile_content_hash) != 64:
                raise ValueError("VOICE_PROVENANCE_REQUIRED")
            content_payload["voice_profile_version_id"] = str(voice_profile_version_id)
            content_payload["voice_profile_content_hash"] = voice_profile_content_hash

        operational_metadata = {
            "distribution_play_id": str(play.id),
            "tactic_id": play.tactic_id,
            "tactic_class": play.tactic_class.value,
            "destination_url": destination_url,
            "referral_token": referral_token,
            "operator_confirmation_required": True,
        }
        if telegram_post:
            operational_metadata["telegram_target_entity_id"] = telegram_peer
            if play.action_type == DistributionActionType.COMMENT:
                post = saved_channel_post_fingerprint(opportunity.metadata, target_url)
                if post:
                    operational_metadata["telegram_comment_post_sha256"] = post
                evidence = comment_language_evidence(opportunity.metadata, target_url, telegram_peer)
                if evidence:
                    operational_metadata["telegram_comment_language"] = evidence
            if play.action_type == DistributionActionType.REPLY and (expected_reply_peer_id or telegram_peer):
                source = latest_group_message(opportunity.metadata, str(opportunity.url))
                text = (source or {}).get("text")
                if (
                    not telegram_peer or not isinstance(text, str) or not text.strip()
                    or source["url"].casefold() != str(target_url).casefold()
                    or (deduplicate_telegram_draft and expected_reply_peer_id != telegram_peer)
                    or text.strip() != (payload.context_text or "").strip()
                ):
                    raise TelegramGroupReviewChanged("The original Telegram group message changed")
                operational_metadata["telegram_reply_text_sha256"] = content_fingerprint(text.strip())
                if telegram_group_review is not None:
                    operational_metadata.update(
                        telegram_reply_context_hash=telegram_group_review.reply_context_hash,
                    )
                elif play.selected_identity_id:
                    identity = distribution_control_plane_service.get_identity(play.selected_identity_id)
                    sender = identity.profile_config.get("telegram_user_id")
                    if type(sender) is int and sender > 0:
                        operational_metadata["telegram_draft_account_id"] = str(sender)
        elif (
            play.platform == DistributionPlatform.TELEGRAM
            and play.action_type == DistributionActionType.STANDALONE_POST
            and telegram_group_review is None
            and play.opportunity_kind == "GROUP"
            and str(target_url).rstrip("/").casefold() == str(opportunity.url).rstrip("/").casefold()
        ):
            peer = telegram_target_peer(opportunity.metadata)
            if peer and peer > 0:
                operational_metadata["telegram_target_entity_id"] = peer
        if (
            play.platform == DistributionPlatform.TELEGRAM and telegram_group_review is None
            and play.opportunity_kind == "GROUP" and play.action_type in {"REPLY", "STANDALONE_POST"}
            and operational_metadata.get("telegram_target_entity_id")
        ):
            operational_metadata.update(group_context_marker(opportunity))
            if play.selected_identity_id and not operational_metadata.get("telegram_draft_account_id"):
                identity = distribution_control_plane_service.get_identity(play.selected_identity_id)
                sender = identity.profile_config.get("telegram_user_id")
                if type(sender) is int and sender > 0:
                    operational_metadata["telegram_draft_account_id"] = str(sender)
        if meta_preview is not None:
            operational_metadata["meta_preview"] = MetaPreviewReference(
                project_id=meta_preview.project_id, version=meta_preview.version,
            ).model_dump(mode="json")
        if bot_tracking_warning:
            operational_metadata["telegram_start_tracking_warning"] = bot_tracking_warning
        if telegram_group_review is not None:
            operational_metadata.update({
                **group_context_marker(opportunity),
                "telegram_group_review_only": True,
                "customer_project_id": str(telegram_group_review.project_id),
                "telegram_draft_account_id": str(telegram_group_review.telegram_user_id),
                "telegram_draft_entity_id": opportunity.metadata.get("telegram_entity_id"),
                "publisher_mode": "CLIENT_OWNED",
            })
        if customer_execution_request_id is not None:
            operational_metadata.update(
                {
                    "customer_execution_request_id": str(customer_execution_request_id),
                    "customer_exact_content_locked": True,
                    "customer_publish_confirmation_required": True,
                }
            )

        action = DistributionActionView(
            id=action_id,
            platform=play.platform,
            opportunity_id=play.opportunity_id,
            distribution_identity_id=play.selected_identity_id if telegram_group_review is None else None,
            campaign_slot_id=slot.id if slot else None,
            experiment_id=experiment_id,
            action_type=play.action_type,
            status=DistributionActionStatus.PREPARED,
            automation_level=play.automation_level,
            attribution_level=play.attribution_level,
            target_url=target_url,
            content_text=payload.content_text,
            content_payload=content_payload,
            tracking_url=tracking_url,
            operational_metadata=operational_metadata,
            prepared_at=datetime.now(UTC),
        )
        experiment = DistributionExperimentView(
            id=experiment_id,
            product_id=product.id,
            distribution_play_id=play.id,
            opportunity_id=play.opportunity_id,
            action_id=action.id,
            status=DistributionExperimentStatus.DRAFT,
            attribution_level=play.attribution_level,
            tracking_url=tracking_url,
            referral_token=referral_token,
        )
        if telegram_group_review is None and not single_telegram_draft:
            self._persist_action(action)
            self._persist_experiment(experiment)
            record_action_basis(self._store, product, play, opportunity, action)
        else:
            rows = [
                (DISTRIBUTION_ACTION_NAMESPACE, str(action.id), action.model_dump(mode="json")),
                (DISTRIBUTION_EXPERIMENT_NAMESPACE, str(experiment.id), experiment.model_dump(mode="json")),
                (ACTION_BASIS_NAMESPACE, str(action.id), action_basis(product, play, opportunity, action)),
            ]
            if telegram_group_review is not None:
                # A concurrent edit, approval, skip or another replacement must win as a unit.
                changes = group_review_changes(self._store, play, telegram_group_review, new_id=action.id)
                if changes is None:
                    raise TelegramGroupReviewChanged("The group conversation already has a draft")
                inserted = self._store.replace_snapshots([
                    *changes, *((ns, key, None, value) for ns, key, value in rows),
                ])
            else:
                inserted = self._store.insert_snapshots(rows)
            if not inserted:
                if telegram_group_review is None:
                    # Do not let a competing execution path approve the winning draft.
                    raise ValueError("This Telegram target was prepared concurrently")
                previous = self.check_telegram_group_review(product.id, play, telegram_group_review)
                if previous is None:
                    raise TelegramGroupReviewChanged("Could not save this group draft consistently")
                return previous
        self._actions[action.id] = action
        self._experiments[experiment.id] = experiment
        return DistributionExecutionPlanView(action=action, experiment=experiment)

    def _require_telegram_language(
        self, product_id: UUID, action: DistributionActionView, *, text: str | None = None,
    ) -> None:
        if not action_language_allowed(self._store, product_id, action, text=text):
            raise ValueError(PUBLICATION_LANGUAGE_NOTICE)

    def bind_group_review_for_publish(
        self,
        project_id: UUID,
        action_id: UUID,
        *,
        expected_target_url: str,
        expected_content_text: str,
        expected_account_id: int,
        expected_reply_scope: TelegramGroupDraftScope | None = None,
    ) -> DistributionActionView:
        """Bind the exact reviewed message to its current executable play; approval remains separate."""
        from app.customer_execution_boundary import TELEGRAM_GROUP_REVIEW_NOTICE

        action = self.get_action(action_id)
        experiment = self.get_experiment(action.experiment_id)
        if (
            action.status != DistributionActionStatus.PREPARED
            or action.operational_metadata.get("telegram_group_review_only") is not True
            or action.distribution_identity_id is not None or action.campaign_slot_id is not None
            or str(action.target_url or "") != expected_target_url
            or action.content_text != expected_content_text
            or experiment.action_id != action.id
            or experiment.status != DistributionExperimentStatus.DRAFT
        ):
            raise ValueError("This group draft changed. Open the saved message again.")
        self._require_telegram_language(experiment.product_id, action)
        match = publishable_group_review(self._store, experiment.product_id, project_id, action)
        if not match:
            raise ValueError(TELEGRAM_GROUP_REVIEW_NOTICE)
        play, scope = match
        if scope.telegram_user_id != expected_account_id:
            raise ValueError("The connected Telegram account changed. Review the saved message again.")
        if action.action_type == DistributionActionType.REPLY and scope != expected_reply_scope:
            raise ValueError("The original Telegram message must be checked again.")
        slot = self.require_active_slot(experiment.product_id, play)
        if slot is None or slot.id != scope.campaign_slot_id:
            raise ValueError(TELEGRAM_GROUP_REVIEW_NOTICE)
        opportunity = current_group_draft_opportunity(self._store, experiment.product_id, play)
        meta = dict(action.operational_metadata)
        meta.pop("telegram_group_review_only")
        if action.action_type == DistributionActionType.REPLY:
            meta.update(
                telegram_reply_context_hash=scope.reply_context_hash,
                telegram_reply_text_sha256=content_fingerprint(action.content_payload["context_text"].strip()),
                telegram_target_entity_id=scope.peer_id,
            )
        meta.update(
            telegram_group_review_previous_play=str(experiment.distribution_play_id),
            telegram_draft_entity_id=int(opportunity.metadata["telegram_entity_id"]),
            distribution_play_id=str(play.id),
            tactic_id=play.tactic_id,
            tactic_class=play.tactic_class.value,
        )
        return self.rebind_telegram_review(action, experiment, play, slot, meta)

    def rebind_telegram_review(self, action, experiment, play, slot, meta, *, guards=()):
        """Keep the original action, preparation evidence and text while replacing the tracking route."""
        if (
            action.status != "PREPARED" or experiment.status != "DRAFT"
            or action.platform != "TELEGRAM" or play.platform != "TELEGRAM"
            or experiment.action_id != action.id or action.experiment_id != experiment.id
            or play.product_id != experiment.product_id or action.action_type != play.action_type
            or slot.distribution_identity_id != play.selected_identity_id
        ):
            raise ValueError("This Telegram draft changed. Open the saved message again.")
        tracking_base = self._tracking_base(meta["destination_url"], play, slot.attribution_route)
        tracking_base, _ = telegram_results_tracking_destination(
            tracking_base,
            experiment.product_id,
            experiment.referral_token,
            play.platform.value,
        )
        tracking_url = self._tracking_builder.build(
            tracking_base,
            product_id=experiment.product_id,
            play_id=play.id,
            opportunity_id=play.opportunity_id,
            action_id=action.id,
            experiment_id=experiment.id,
            medium=play.tactic_class.value,
        )
        bound = action.model_copy(
            update={
                "opportunity_id": play.opportunity_id,
                "distribution_identity_id": play.selected_identity_id,
                "campaign_slot_id": slot.id,
                "tracking_url": HttpUrl(tracking_url),
                "operational_metadata": meta,
                "automation_level": play.automation_level,
                "attribution_level": play.attribution_level,
            }
        )
        updated = experiment.model_copy(
            update={
                "distribution_play_id": play.id,
                "opportunity_id": play.opportunity_id,
                "attribution_level": play.attribution_level,
                "tracking_url": tracking_url,
            }
        )
        # A concurrent edit, skip or second confirmation cannot partially rebind the pair.
        changes = list(guards)
        for namespace, old, new in (
            (DISTRIBUTION_ACTION_NAMESPACE, action, bound),
            (DISTRIBUTION_EXPERIMENT_NAMESPACE, experiment, updated),
        ):
            raw = self._store.get(namespace, str(old.id))
            if raw is None or type(old).model_validate(raw) != old:
                raise ValueError("This Telegram draft changed. Open the saved message again.")
            changes.append((namespace, str(old.id), raw, new.model_dump(mode="json")))
        if not self._store.replace_snapshots(changes):
            raise ValueError("This Telegram draft changed. Open the saved message again.")
        self._actions[action.id] = bound
        self._experiments[experiment.id] = updated
        return bound

    def edit(
        self,
        action_id: UUID,
        payload: DistributionActionEditRequest,
    ) -> DistributionExecutionPlanView:
        action = self.get_action(action_id)
        if action.status != DistributionActionStatus.PREPARED:
            raise ValueError("Only PREPARED DistributionAction objects can be edited")
        if action.operational_metadata.get("customer_exact_content_locked") is True:
            raise ValueError(
                "Customer-requested action content is locked until the customer reviews a new draft"
            )
        require_customer_bound_mutation_scope(action, "editing")

        content_payload = dict(action.content_payload)
        if payload.context_text is not None:
            content_payload["context_text"] = payload.context_text
        if payload.title is not None:
            content_payload["title"] = payload.title.strip()
        if (
            payload.content_text is not None and payload.content_text != action.content_text
        ) or (
            payload.target_url is not None and str(payload.target_url) != str(action.target_url)
        ):
            content_payload.pop("creative_plan", None)
        for key in (
            "disclosure_included",
            "ai_disclosure_included",
            "community_policy_constraints_confirmed",
        ):
            value = getattr(payload, key)
            if value is not None:
                content_payload[key] = value
        updated = action.model_copy(
            update={
                "target_url": payload.target_url or action.target_url,
                "content_text": (
                    payload.content_text if payload.content_text is not None else action.content_text
                ),
                "content_payload": content_payload,
            }
        )
        experiment = self.get_experiment(updated.experiment_id)
        self._require_telegram_language(experiment.product_id, updated)
        self._replace_unchanged_action(action, updated)
        return DistributionExecutionPlanView(action=updated, experiment=experiment)

    def attach_conversion_path(
        self,
        action_id: UUID,
        assessment: dict,
    ) -> DistributionActionView:
        action = self.get_action(action_id)
        if action.status != DistributionActionStatus.PREPARED:
            raise ValueError("Conversion path can only be attached to a PREPARED action")
        content_payload = dict(action.content_payload)
        content_payload["conversion_path"] = dict(assessment)
        content_payload["conversion_path_status"] = str(assessment.get("status") or "")
        updated = action.model_copy(update={"content_payload": content_payload})
        self._actions[action_id] = updated
        self._persist_action(updated)
        return updated

    def approve(
        self,
        action_id: UUID,
        *,
        expected_target_url: str | None = None,
        expected_content_text: str | None = None,
    ) -> DistributionExecutionPlanView:
        action = self.get_action(action_id)
        if expected_target_url is not None and str(action.target_url or "") != expected_target_url:
            raise ValueError("Reviewed destination changed; open the draft again")
        if expected_content_text is not None and str(action.content_text or "") != expected_content_text:
            raise ValueError("Reviewed text changed; open the draft again")
        if action.operational_metadata.get("telegram_group_review_previous_play") and (
            expected_content_text is None or expected_target_url is None
        ):
            raise ValueError("Confirm the exact group message and destination before approval.")
        require_customer_bound_mutation_scope(action, "approval")
        if action.status != DistributionActionStatus.PREPARED:
            raise ValueError("Only PREPARED DistributionAction objects can be approved")
        self._require_customer_publish_confirmation(action)
        experiment = self.get_experiment(action.experiment_id)
        self._require_telegram_language(experiment.product_id, action)
        if action.operational_metadata.get("telegram_comment_previous_play"):
            from app.telegram_channel_review import RECHECK_NOTICE, restored_comment_current

            project_id = UUID(action.operational_metadata["customer_project_id"])
            if (
                expected_target_url is None or expected_content_text is None
                or not restored_comment_current(self._store, project_id, experiment.product_id, action)
            ):
                raise ValueError(RECHECK_NOTICE)
        play_id = UUID(str(action.operational_metadata["distribution_play_id"]))
        play = self._find_play(experiment.product_id, play_id)
        opportunity = audience_intelligence_service.find_opportunity(action.opportunity_id)
        self.require_active_slot(experiment.product_id, play)
        self._validate_action_ready_for_approval(action)

        identity = None
        if action.distribution_identity_id is not None:
            identity = distribution_control_plane_service.get_identity(
                action.distribution_identity_id
            )
        policy = None
        if play.community_policy_required:
            try:
                policy = distribution_control_plane_service.get_policy(action.opportunity_id)
            except KeyError:
                policy = None
        template = next(item for item in TACTIC_CATALOG if item.tactic_id == play.tactic_id)
        decision = self._execution_policy.evaluate(
            opportunity,
            play.action_type,
            identity=identity,
            community_policy=policy,
            has_direct_product_link=template.has_direct_product_link,
            has_product_mention=template.has_product_mention,
        )
        if not decision.allowed:
            raise ValueError("; ".join(decision.reasons))

        mechanism = str(action.content_payload.get("conversion_mechanism") or "").upper()
        if mechanism in {"PROFILE_CLICK", "REPLY_ENGAGEMENT"}:
            if action.campaign_slot_id is None:
                raise ValueError("Profile-based conversion requires a CampaignSlot")
            distribution_control_plane_service.bind_profile_experiment(
                action.campaign_slot_id,
                experiment.id,
            )

        return self._set_approved(action, experiment)

    def approve_outreach(self, action_id: UUID) -> DistributionExecutionPlanView:
        action = self.get_action(action_id)
        require_customer_bound_mutation_scope(action, "outreach approval")
        if action.action_type != DistributionActionType.OUTREACH_EMAIL:
            raise ValueError("Dedicated outreach approval only accepts OUTREACH_EMAIL actions")
        if action.status != DistributionActionStatus.PREPARED:
            raise ValueError("Only PREPARED outreach actions can be approved")
        self._require_customer_publish_confirmation(action)
        if not str(action.content_text or "").strip():
            raise ValueError("Outreach email requires exact drafted content before approval")
        experiment = self.get_experiment(action.experiment_id)
        if experiment.status != DistributionExperimentStatus.DRAFT:
            raise ValueError("Outreach experiment must be DRAFT before approval")
        play_id = UUID(str(action.operational_metadata["distribution_play_id"]))
        play = self._find_play(experiment.product_id, play_id)
        if play.tactic_class != DistributionTacticClass.OUTREACH:
            raise ValueError("Outreach action must belong to an OUTREACH DistributionPlay")
        return self._set_approved(action, experiment)

    def _set_approved(
        self,
        action: DistributionActionView,
        experiment: DistributionExperimentView,
    ) -> DistributionExecutionPlanView:
        approved_action = action.model_copy(update={"status": DistributionActionStatus.APPROVED})
        approved_experiment = experiment.model_copy(
            update={"status": DistributionExperimentStatus.APPROVED}
        )
        self._replace_unchanged_action(action, approved_action)
        self._experiments[experiment.id] = approved_experiment
        self._persist_experiment(approved_experiment)
        return DistributionExecutionPlanView(
            action=approved_action,
            experiment=approved_experiment,
        )

    def _replace_unchanged_action(
        self, action: DistributionActionView, replacement: DistributionActionView
    ) -> None:
        key = str(action.id)
        saved = self._store.get(DISTRIBUTION_ACTION_NAMESPACE, key)
        if (
            saved is None
            or DistributionActionView.model_validate(saved) != action
            or not self._store.compare_and_swap(
                DISTRIBUTION_ACTION_NAMESPACE, key, saved, replacement.model_dump(mode="json")
            )
        ):
            raise ValueError("This draft changed; open it again before making a decision")
        self._actions[action.id] = replacement

    def update_customer_telegram_draft(
        self,
        action_id: UUID,
        *,
        expected_target_url: str,
        expected_content_text: str,
        edited_text: str | None,
    ) -> DistributionActionView:
        """Only change an unapproved standalone customer draft, never its target."""
        action = self.get_action(action_id)
        if (
            action.platform != DistributionPlatform.TELEGRAM
            or action.status != DistributionActionStatus.PREPARED
            or not action.target_url
            or str(action.target_url) != expected_target_url
            or str(action.content_text or "") != expected_content_text
            or action.operational_metadata.get("customer_exact_content_locked") is True
        ):
            raise ValueError("This draft is no longer editable; open it again")
        require_customer_bound_mutation_scope(action, "manual draft review")
        if edited_text is None:
            experiment = self.get_experiment(action.experiment_id)
            if experiment.status != DistributionExperimentStatus.DRAFT:
                raise ValueError("Only a draft experiment can be skipped from review")
            updated = action.model_copy(update={
                "status": DistributionActionStatus.SKIPPED,
                "operational_metadata": {**action.operational_metadata, "customer_skipped_target": True},
            })
            self._replace_unchanged_action(action, updated)
            cancelled = experiment.model_copy(
                update={"status": DistributionExperimentStatus.CANCELLED}
            )
            self._persist_experiment(cancelled)
            self._experiments[cancelled.id] = cancelled
        else:
            if not edited_text.strip() or len(edited_text) > 4000:
                raise ValueError("Enter Telegram text of 1–4000 characters")
            experiment = self.get_experiment(action.experiment_id)
            self._require_telegram_language(experiment.product_id, action, text=edited_text.strip())
            changes = {"content_text": edited_text.strip()}
            if action.operational_metadata.get("telegram_group_review_only"):
                changes["operational_metadata"] = {
                    **action.operational_metadata, "telegram_group_edited_at": datetime.now(UTC).isoformat(),
                }
            updated = action.model_copy(update=changes)
            self._replace_unchanged_action(action, updated)
        return updated

    def skip(self, action_id: UUID) -> DistributionExecutionPlanView:
        action = self.get_action(action_id)
        require_customer_bound_mutation_scope(action, "skip")
        if action.status not in {
            DistributionActionStatus.PREPARED,
            DistributionActionStatus.APPROVED,
        }:
            raise ValueError("Only PREPARED or APPROVED actions can be skipped")
        experiment = self.get_experiment(action.experiment_id)
        skipped_action = action.model_copy(update={"status": DistributionActionStatus.SKIPPED})
        cancelled_experiment = experiment.model_copy(
            update={"status": DistributionExperimentStatus.CANCELLED}
        )
        self._replace_unchanged_action(action, skipped_action)
        self._experiments[experiment.id] = cancelled_experiment
        self._persist_experiment(cancelled_experiment)
        return DistributionExecutionPlanView(
            action=skipped_action,
            experiment=cancelled_experiment,
        )

    def mark_executed(
        self,
        action_id: UUID,
        payload: DistributionActionExecutionRequest,
    ) -> DistributionExecutionPlanView:
        action = self.get_action(action_id)
        require_customer_bound_mutation_scope(action, "completion")
        if action.status != DistributionActionStatus.APPROVED:
            raise ValueError("Action must be APPROVED before it can be marked executed")
        experiment = self.get_experiment(action.experiment_id)
        metadata = dict(action.operational_metadata)
        if payload.external_reference is not None:
            metadata["external_reference"] = payload.external_reference
        if payload.executed_url is not None:
            metadata["executed_url"] = str(payload.executed_url)
        if payload.notes is not None:
            metadata["execution_notes"] = payload.notes

        executed_action = action.model_copy(
            update={
                "status": DistributionActionStatus.EXECUTED,
                "executed_at": datetime.now(UTC),
                "operational_metadata": metadata,
            }
        )
        running_experiment = experiment.model_copy(
            update={"status": DistributionExperimentStatus.RUNNING}
        )
        self._actions[action.id] = executed_action
        self._experiments[experiment.id] = running_experiment
        self._persist_action(executed_action)
        self._persist_experiment(running_experiment)
        return DistributionExecutionPlanView(
            action=executed_action,
            experiment=running_experiment,
        )

    def record_external_observation(
        self,
        action_id: UUID,
        *,
        provider: str,
        observation: dict,
    ) -> DistributionActionView:
        action = self.get_action(action_id)
        metadata = dict(action.operational_metadata)
        observations = dict(metadata.get("external_observations") or {})
        observations[provider] = dict(observation)
        metadata["external_observations"] = observations
        updated = action.model_copy(update={"operational_metadata": metadata})
        self._actions[action_id] = updated
        self._persist_action(updated)
        return updated

    def finish_experiment(self, experiment_id: UUID) -> DistributionExperimentView:
        experiment = self.get_experiment(experiment_id)
        if experiment.status != DistributionExperimentStatus.RUNNING:
            raise ValueError("Only RUNNING DistributionExperiments can be finished")
        finished = experiment.model_copy(update={"status": DistributionExperimentStatus.FINISHED})
        self._experiments[experiment_id] = finished
        self._persist_experiment(finished)
        return finished

    def get_action(self, action_id: UUID) -> DistributionActionView:
        # Worker execution and customer review must observe the same saved state.
        payload = self._store.get(DISTRIBUTION_ACTION_NAMESPACE, str(action_id))
        if payload is None:
            self._actions.pop(action_id, None)
            raise KeyError(action_id)
        action = DistributionActionView.model_validate(payload)
        self._actions[action_id] = action
        return action

    def get_experiment(self, experiment_id: UUID) -> DistributionExperimentView:
        payload = self._store.get(DISTRIBUTION_EXPERIMENT_NAMESPACE, str(experiment_id))
        if payload is None:
            self._experiments.pop(experiment_id, None)
            raise KeyError(experiment_id)
        experiment = DistributionExperimentView.model_validate(payload)
        self._experiments[experiment.id] = experiment
        return experiment

    def list_experiments(
        self,
        product_id: UUID | None = None,
    ) -> list[DistributionExperimentView]:
        experiments = [
            DistributionExperimentView.model_validate(payload)
            for payload in self._store.list_namespace(DISTRIBUTION_EXPERIMENT_NAMESPACE)
        ]
        self._experiments = {experiment.id: experiment for experiment in experiments}
        if product_id is not None:
            experiments = [
                experiment for experiment in experiments if experiment.product_id == product_id
            ]
        return sorted(experiments, key=lambda experiment: str(experiment.id))

    def recent_telegram_group_posts(
        self, product_id: UUID, identity_id: UUID | None, group_url: str,
    ) -> list[str]:
        """Use only our own sent introductions in this product, identity and group."""
        if identity_id is None:
            return []
        target = group_url.rstrip("/").casefold()
        own_posts = []
        for experiment in self.list_experiments(product_id):
            try:
                action = self.get_action(experiment.action_id)
            except KeyError:
                continue
            if (
                action.distribution_identity_id == identity_id
                and action.platform == DistributionPlatform.TELEGRAM
                and action.action_type == DistributionActionType.STANDALONE_POST
                and action.status == DistributionActionStatus.EXECUTED
                and str(action.target_url or "").rstrip("/").casefold() == target
                and action.content_text and action.executed_at
            ):
                own_posts.append((action.executed_at.timestamp(), str(action.id), action.content_text[:220]))
        return [text for _, _, text in sorted(own_posts, reverse=True)[:2]]

    def resolve_experiment(
        self,
        *,
        experiment_id: UUID | None = None,
        referral_token: str | None = None,
        action_id: UUID | None = None,
    ) -> tuple[DistributionExperimentView, str]:
        resolved: list[tuple[DistributionExperimentView, str]] = []
        if experiment_id is not None:
            resolved.append((self.get_experiment(experiment_id), "experiment_id"))
        if action_id is not None:
            action = self.get_action(action_id)
            if action.experiment_id is None:
                raise KeyError(action_id)
            resolved.append((self.get_experiment(action.experiment_id), "action_id"))
        if referral_token:
            matches = [
                experiment
                for experiment in self.list_experiments()
                if experiment.referral_token == referral_token
            ]
            if len(matches) != 1:
                raise KeyError(referral_token)
            resolved.append((matches[0], "referral_token"))
        if not resolved:
            raise ValueError("At least one DistributionExperiment attribution identifier is required")

        experiment_ids = {experiment.id for experiment, _ in resolved}
        if len(experiment_ids) != 1:
            raise ValueError("Attribution identifiers point to different DistributionExperiments")
        methods = "+".join(method for _, method in resolved)
        return resolved[0][0], methods

    def get_plan(self, action_id: UUID) -> DistributionExecutionPlanView:
        action = self.get_action(action_id)
        return DistributionExecutionPlanView(
            action=action,
            experiment=self.get_experiment(action.experiment_id),
        )

    def _find_play(self, product_id: UUID, play_id: UUID) -> DistributionPlayView:
        from app.distribution_play_service import distribution_play_service

        return distribution_play_service.find(product_id, play_id)

    def require_active_slot(
        self,
        product_id: UUID,
        play: DistributionPlayView,
    ):
        if not play.identity_required:
            return None
        if play.selected_identity_id is None:
            raise ValueError("Identity-backed play has no selected Distribution Identity")
        if play.platform == DistributionPlatform.TELEGRAM:
            try:
                identity = distribution_control_plane_service.get_identity(play.selected_identity_id)
            except KeyError as exc:
                raise ValueError("Distribution Identity is no longer available") from exc
            if identity.status != DistributionIdentityStatus.ACTIVE:
                raise ValueError("Distribution Identity is not active")
        try:
            slot = distribution_control_plane_service.find_active_slot(
                play.selected_identity_id,
                product_id,
            )
        except KeyError as exc:
            raise ValueError(
                "Activate a CampaignSlot for the selected Distribution Identity before execution"
            ) from exc
        if play.platform == DistributionPlatform.TELEGRAM and not current_telegram_slot(
            slot, product_id, datetime.now(UTC),
        ):
            raise ValueError(TELEGRAM_SLOT_REQUIRED)
        return slot

    def _resolve_destination(
        self,
        product: ProductProfileView,
        payload: DistributionExecutionPrepareRequest,
    ) -> str:
        if payload.destination_url is not None:
            return str(payload.destination_url)
        if product.reference_links:
            return str(product.reference_links[0])
        raise ValueError("A destination_url or product reference link is required")

    def _resolve_target(
        self,
        play: DistributionPlayView,
        opportunity_url,
        explicit_target,
    ):
        if explicit_target is not None:
            return explicit_target
        if play.action_type == DistributionActionType.STANDALONE_POST:
            return opportunity_url
        return None

    def _tracking_base(
        self,
        destination_url: str,
        play: DistributionPlayView,
        slot_route: str | None,
    ) -> str:
        if slot_route and play.attribution_level.value in {"PROFILE", "CAMPAIGN"}:
            return slot_route
        return destination_url

    def _require_customer_publish_confirmation(self, action: DistributionActionView) -> None:
        metadata = action.operational_metadata
        if (
            metadata.get("customer_publish_confirmation_required") is True
            and not metadata.get("customer_publish_confirmed_at")
        ):
            raise ValueError(
                "Customer publish confirmation is required before this prepared action can be approved"
            )

    def _validate_action_ready_for_approval(self, action: DistributionActionView) -> None:
        if action.content_payload.get("conversion_mechanism"):
            conversion_status = str(
                action.content_payload.get("conversion_path_status") or ""
            ).upper()
            if conversion_status != "READY":
                path = action.content_payload.get("conversion_path")
                blockers = path.get("blockers") if isinstance(path, dict) else []
                detail = "; ".join(str(item) for item in (blockers or []))
                suffix = f": {detail}" if detail else ""
                raise ValueError(
                    "Conversion path must be READY before action approval" + suffix
                )

        if action.action_type in {
            DistributionActionType.COMMENT,
            DistributionActionType.REPLY,
        }:
            if action.target_url is None:
                raise ValueError("Comment/reply action requires a concrete target URL")
            if not str(action.content_payload.get("context_text") or "").strip():
                raise ValueError("Comment/reply action requires local context before approval")
            if not str(action.content_text or "").strip():
                raise ValueError("Comment/reply action requires drafted content before approval")
            return

        if action.action_type == DistributionActionType.STANDALONE_POST:
            if action.target_url is None:
                raise ValueError("Standalone post requires a target community URL")
            if not str(action.content_text or "").strip():
                raise ValueError("Standalone post requires drafted content before approval")
            if (
                action.platform == DistributionPlatform.REDDIT
                and not str(action.content_payload.get("title") or "").strip()
            ):
                raise ValueError("Reddit standalone post requires a title before approval")
            return

        if action.action_type == DistributionActionType.ORGANIC_VIDEO:
            if not str(action.content_text or "").strip():
                raise ValueError("Organic video requires a script/creative brief before approval")

    def _persist_action(self, action: DistributionActionView) -> None:
        self._store.put(
            DISTRIBUTION_ACTION_NAMESPACE,
            str(action.id),
            action.model_dump(mode="json"),
        )

    def _persist_experiment(self, experiment: DistributionExperimentView) -> None:
        self._store.put(
            DISTRIBUTION_EXPERIMENT_NAMESPACE,
            str(experiment.id),
            experiment.model_dump(mode="json"),
        )

    def reset(self) -> None:
        self._actions.clear()
        self._experiments.clear()
        if self._store.ephemeral:
            self._store.clear_namespace(DISTRIBUTION_ACTION_NAMESPACE)
            self._store.clear_namespace(DISTRIBUTION_EXPERIMENT_NAMESPACE)
            self._store.clear_namespace("distribution_action_basis")


distribution_execution_service = InMemoryDistributionExecutionService()
