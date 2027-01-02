import json
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl, PrivateAttr

from app.audience_intelligence_service import audience_intelligence_service
from app.community_voice import (
    COMMUNITY_CREATIVE_GUIDANCE,
    COMMUNITY_CREATIVE_PROMPT_VERSION,
    VoiceVariantId,
    build_voice_context,
)
from app.config import get_settings
from app.conversion_scenarios import (
    TELEGRAM_PROFILE_INTEREST,
    DraftVariantBrief,
    conversion_scenario_planner,
)
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_schemas import (
    DistributionExecutionPlanView,
    DistributionExecutionPrepareRequest,
    MessageCreativePlan,
)
from app.distribution_execution_service import (
    InMemoryDistributionExecutionService,
    distribution_execution_service,
)
from app.distribution_play_planner import TACTIC_CATALOG
from app.distribution_play_schemas import DistributionPlayStatus, DistributionPlayView
from app.distribution_schemas import (
    CommunityPolicyView,
    DistributionOpportunityView,
)
from app.distribution_types import (
    DistributionActionType,
    DistributionPlatform,
)
from app.llm import LLMMessage, LLMProvider, get_llm_provider
from app.marketing_intelligence import marketing_task_for_action, render_marketing_guidance
from app.openai_usage import openai_task_options, openai_usage_context
from app.persisted_voice_writer import (
    PERSISTED_ACTION_SYSTEM_PROMPT,
    PERSISTED_COMMUNITY_PROMPT,
    PERSISTED_COMMUNITY_PROMPT_VERSION,
    validate_profile_click_draft,
    writer_voice_payload,
)
from app.project_marketing_memory import (
    ProjectMarketingMemoryService,
    project_marketing_memory_service,
)
from app.publication_ratings import rating_examples
from app.reddit_research import action_target_is_fresh
from app.runtime_store import get_runtime_store
from app.schemas import ProductProfileView, product_prompt_facts
from app.telegram_draft_capacity import telegram_draft_capacity
from app.telegram_group_cadence import require_group_draft_cadence
from app.telegram_group_draft_history import (
    TelegramGroupReviewChanged,
    group_review_changes,
    pending_group_review_opportunities,
)
from app.telegram_group_draft_scope import TelegramGroupDraftScope, current_group_draft_opportunity
from app.telegram_message_precheck import (
    NO_TELEGRAM_CONTEXT,
    TelegramUnreadableContext,
    precheck_telegram_target,
)
from app.telegram_processed_targets import (
    processed_telegram_target_keys,
    telegram_target_keys,
    telegram_target_peer,
)
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import language_for_target, project_languages, text_matches_languages
from app.telegram_review_policy import telegram_review_policy
from app.telegram_search_languages import search_languages
from app.telegram_target_excerpt import compact_telegram_target
from app.telegram_writer_examples import writer_examples
from app.telegram_writer_media import SelectedPhoto, read_selected_photo
from app.telegram_writer_v18 import telegram_v18_enabled, writer_prompt, writer_version
from app.voice_draft_cache import VoiceDraftCache
from app.voice_profiles import VoiceProfileService, fingerprint, source_snapshot


class DistributionAutoPrepareRequest(BaseModel):
    destination_url: HttpUrl | None = None


class DistributionContentDraft(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    context_text: str = Field(min_length=10, max_length=8000)
    content_text: str = Field(min_length=10, max_length=12000)
    rationale: str = Field(min_length=5, max_length=2000)
    disclosure_included: bool = False
    ai_disclosure_included: bool = False
    voice_profile_version_id: UUID | None = None
    voice_profile_content_hash: str | None = None
    creative_plan: MessageCreativePlan | None = None
    _rating_references: list[dict[str, str]] = PrivateAttr(default_factory=list)

    def preparation_provenance(self) -> dict:
        fields = {}
        if self.voice_profile_version_id is not None:
            fields["voice_profile_version_id"] = self.voice_profile_version_id
            fields["voice_profile_content_hash"] = self.voice_profile_content_hash
        if self._rating_references:
            fields["publication_rating_references"] = self._rating_references
        return fields


@dataclass(frozen=True, slots=True)
class PreparedDraftVariant:
    brief: DraftVariantBrief
    plan: DistributionExecutionPlanView


@dataclass(frozen=True, slots=True)
class SelectedActionTarget:
    url: str | None
    context_text: str
    source: str
    photo: bool = False
    group_register_excerpt: str = ""
    # Publisher evidence is never part of the writer's prompt.
    reply_peer_id: int | None = field(default=None, repr=False)


class ActionTargetSelector:
    def select(
        self,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
    ) -> SelectedActionTarget:
        if play.action_type in {
            DistributionActionType.COMMENT,
            DistributionActionType.REPLY,
        }:
            candidates = (
                self._telegram_latest_target(play, opportunity)
                if opportunity.platform == DistributionPlatform.TELEGRAM
                else self._candidate_targets(opportunity)
            )
            if not candidates:
                raise ValueError(
                    "No concrete public ActionTarget is available; enrich the opportunity first"
                )
            candidate = candidates[0]
            context = self._target_context(candidate, opportunity)
            selected_photo = (
                opportunity.platform == DistributionPlatform.TELEGRAM
                and candidate.get("media_kind") == "MessageMediaPhoto"
            )
            visual_target = selected_photo and telegram_v18_enabled()
            if len(context.strip()) < 10 and not visual_target:
                raise ValueError(
                    "ActionTarget has insufficient local context; enrich the opportunity before drafting"
                )
            if opportunity.platform == DistributionPlatform.TELEGRAM:
                precheck = precheck_telegram_target(context)
                if not precheck.eligible and not visual_target:
                    raise ValueError(
                        f"Telegram ActionTarget precheck blocked: {precheck.reason}"
                    )
            return SelectedActionTarget(
                url=str(candidate["url"]),
                context_text=context,
                source=str(candidate.get("source") or "enrichment"),
                photo=selected_photo,
                reply_peer_id=(
                    telegram_target_peer(opportunity.metadata)
                    if opportunity.platform == DistributionPlatform.TELEGRAM
                    and play.action_type == DistributionActionType.REPLY else None
                ),
            )

        if play.action_type == DistributionActionType.STANDALONE_POST:
            if opportunity.url is None:
                raise ValueError("Standalone post requires a concrete community Opportunity URL")
            if opportunity.platform == DistributionPlatform.TELEGRAM:
                metadata = opportunity.metadata or {}
                if (
                    metadata.get("native_research_status") != "VERIFIED"
                    or metadata.get("community_fit_pass") is not True
                    or metadata.get("action_target_mode") != "STANDALONE_POST"
                    or (metadata.get("surface_capabilities") or {}).get(
                        "standalone_post"
                    ) != "AVAILABLE"
                ):
                    raise ValueError(
                        "Telegram group standalone draft needs verified audience and group surface"
                    )
                target_url = str(metadata.get("action_target_url") or "")
                community_url = str(opportunity.url).rstrip("/")
                if target_url.rstrip("/") != community_url:
                    raise ValueError("Telegram standalone target must be the exact group URL")
                context = "Telegram group: " + str(opportunity.title or "")
                about = str(metadata.get("about") or "").strip()
                if about:
                    context += "\nGroup description: " + about[:1000]
                excerpt = ""
                if telegram_v18_enabled():
                    recent = [
                        item for item in (metadata.get("recent_context") or [])
                        if isinstance(item, dict) and self._telegram_message_id(item)
                        and str(item.get("url") or "").casefold().startswith(community_url.casefold() + "/")
                    ]
                    latest = max(recent, key=self._telegram_message_id, default={})
                    excerpt = str(latest.get("text") or "")[:220]
                return SelectedActionTarget(
                    url=target_url, context_text=context,
                    source="telegram_native.group_description",
                    group_register_excerpt=excerpt,
                )
            return SelectedActionTarget(
                url=str(opportunity.url),
                context_text=self._opportunity_context(opportunity),
                source="opportunity",
            )

        return SelectedActionTarget(
            url=None,
            context_text=self._opportunity_context(opportunity),
            source="opportunity",
        )

    def _telegram_latest_target(
        self,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
    ) -> list[dict]:
        """Never substitute a stale enrichment/evidence hit for the native latest post."""
        metadata = opportunity.metadata if isinstance(opportunity.metadata, dict) else {}
        target_url, latest = self._telegram_latest_message(play, metadata)
        return [
            {
                "url": target_url,
                "title": opportunity.title,
                "snippet": str(latest.get("text") or ""),
                "source": "telegram_native.latest_message",
                "media_kind": latest.get("media_kind"),
            }
        ]

    def unreadable_telegram_target(self, play: DistributionPlayView, metadata: dict) -> bool:
        """A local exclusion only. Unknown or changed targets still need the regular checks."""
        if play.platform != DistributionPlatform.TELEGRAM or play.action_type not in {
            DistributionActionType.COMMENT, DistributionActionType.REPLY,
        }:
            return False
        try:
            self._telegram_latest_message(play, metadata)
        except TelegramUnreadableContext:
            return True
        except ValueError:
            return False
        return False

    def _telegram_latest_message(self, play: DistributionPlayView, metadata: dict) -> tuple[str, dict]:
        if str(metadata.get("native_research_status") or "").upper() != "VERIFIED":
            raise ValueError("Telegram ActionTarget requires verified native research")
        expected_mode = (
            "CHANNEL_COMMENT"
            if play.action_type == DistributionActionType.COMMENT
            else "GROUP_REPLY"
        )
        mode = str(metadata.get("action_target_mode") or "").upper()
        if mode and mode != expected_mode:
            raise ValueError("Telegram ActionTarget mode differs from the planned action")
        target_url = str(metadata.get("action_target_url") or "").strip()
        if not metadata.get("action_target_specific") or not self._is_action_target(
            DistributionPlatform.TELEGRAM, target_url
        ):
            raise ValueError("Telegram ActionTarget has no available latest message")

        recent = metadata.get("recent_context")
        if not isinstance(recent, list) or not recent:
            raise ValueError("Telegram ActionTarget latest message has not been observed")
        candidates = [
            item
            for item in recent
            if isinstance(item, dict)
            and self._telegram_message_id(item) is not None
        ]
        if not candidates:
            raise ValueError("Telegram ActionTarget latest message identity is unknown")
        latest = max(candidates, key=self._telegram_message_id)
        latest_url = str(latest.get("url") or "").strip()
        if (
            not latest_url
            or latest_url.rstrip("/").split("?", 1)[0]
            != target_url.rstrip("/").split("?", 1)[0]
        ):
            raise ValueError("Telegram ActionTarget is not the latest native message")
        # A verified audience alone cannot justify an unrelated canned reply.
        # If the newest post is media-only and we have no usable context,
        # do not silently fall back to the community title or older posts.
        if not str(latest.get("text") or "").strip() and not (
            telegram_v18_enabled() and latest.get("media_kind") == "MessageMediaPhoto"
        ):
            if not self._confirmed_empty_target(recent, target_url):
                raise ValueError("Telegram ActionTarget latest message identity is unknown")
            raise TelegramUnreadableContext(NO_TELEGRAM_CONTEXT)
        return target_url, latest

    @staticmethod
    def _confirmed_empty_target(recent: list, target_url: str) -> bool:
        # A malformed or conflicting row could hide a newer message. Only a
        # unique newest ID in this chat can yield the turn to another target.
        target = canonical_public_post(target_url)
        if not target:
            return False
        chat, number = target.rsplit("/", 1)
        ids = []
        for item in recent:
            url = canonical_public_post(item.get("url")) if isinstance(item, dict) else None
            if not url or url.rsplit("/", 1)[0] != chat:
                return False
            message_id = int(url.rsplit("/", 1)[1])
            raw = item.get("message_id")
            if raw is not None and (type(raw) is not int or raw != message_id):
                return False
            ids.append(message_id)
        return bool(ids) and max(ids) == int(number) and ids.count(int(number)) == 1

    @staticmethod
    def _telegram_message_id(context: dict) -> int | None:
        raw = context.get("message_id")
        if raw is not None:
            try:
                message_id = int(raw)
                return message_id if message_id > 0 else None
            except (TypeError, ValueError):
                return None
        # Legacy saved snapshots have URLs but no explicit message_id.
        path = urlsplit(str(context.get("url") or "")).path
        tail = path.strip("/").rsplit("/", 1)[-1]
        return int(tail) if tail.isdigit() and int(tail) > 0 else None

    def _candidate_targets(self, opportunity: DistributionOpportunityView) -> list[dict]:
        candidates: list[dict] = []
        seen: set[str] = set()

        enrichment = opportunity.metadata.get("enrichment", {})
        raw_targets = enrichment.get("action_targets", [])
        for raw in raw_targets:
            if not isinstance(raw, dict) or not raw.get("url"):
                continue
            url = str(raw["url"])
            if not self._is_action_target(opportunity.platform, url) or url in seen:
                continue
            if (
                opportunity.platform == DistributionPlatform.REDDIT
                and not action_target_is_fresh(raw)
            ):
                continue
            candidates.append({**raw, "source": "enrichment.action_targets"})
            seen.add(url)

        if opportunity.platform == DistributionPlatform.REDDIT:
            return candidates

        for evidence in opportunity.evidence:
            if not isinstance(evidence, dict) or not evidence.get("url"):
                continue
            url = str(evidence["url"])
            if not self._is_action_target(opportunity.platform, url) or url in seen:
                continue
            candidates.append(
                {
                    "url": url,
                    "title": evidence.get("title"),
                    "snippet": evidence.get("snippet"),
                    "source": "opportunity.evidence",
                }
            )
            seen.add(url)
        return candidates

    def _is_action_target(self, platform: DistributionPlatform, url: str) -> bool:
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return False
        host = parts.netloc.lower().removeprefix("www.")
        segments = [segment for segment in parts.path.split("/") if segment]
        lowered = [segment.lower() for segment in segments]

        if platform == DistributionPlatform.TELEGRAM:
            if host not in {"t.me", "telegram.me"}:
                return False
            if segments and segments[0] == "s":
                segments = segments[1:]
            return len(segments) >= 2 and segments[-1].isdigit()
        if platform == DistributionPlatform.INSTAGRAM:
            return (
                (host == "instagram.com" or host.endswith(".instagram.com"))
                and bool(lowered)
                and lowered[0] in {"p", "reel", "reels"}
            )
        if platform == DistributionPlatform.REDDIT:
            return (
                (host == "reddit.com" or host.endswith(".reddit.com"))
                and "r" in lowered
                and "comments" in lowered
            )
        if platform == DistributionPlatform.TIKTOK:
            return (
                (host == "tiktok.com" or host.endswith(".tiktok.com"))
                and "video" in lowered
            )
        return False

    def _target_context(
        self,
        candidate: dict,
        opportunity: DistributionOpportunityView,
    ) -> str:
        title = str(candidate.get("title") or "").strip()
        snippet = str(candidate.get("snippet") or "").strip()
        # Telegram text must be the selected native message, without community
        # title or other older-post context that the model could misattribute.
        if candidate.get("source") == "telegram_native.latest_message":
            return snippet
        parts = [part for part in (title, snippet) if part]
        if parts:
            return "\n".join(parts)
        return self._opportunity_context(opportunity)

    def _opportunity_context(self, opportunity: DistributionOpportunityView) -> str:
        evidence = [
            str(item.get("snippet") or "").strip()
            for item in opportunity.evidence[:3]
            if isinstance(item, dict) and item.get("snippet")
        ]
        parts = [
            f"Opportunity: {opportunity.title}",
            f"Platform: {opportunity.platform.value}",
            str(opportunity.rationale or "").strip(),
            *evidence,
        ]
        return "\n".join(part for part in parts if part)[:8000]


ACTION_DRAFT_SYSTEM_PROMPT = """You are Partizan's marketing message writer.
Prepare ONE concise and relevant message for the selected marketing opportunity.

The constant objective is to attract interested potential customers to the
product. A compelling reaction, relevant opinion, or recognizable author voice
can serve conversion better than generic advice or a polite explanation.

Use the product positioning, intended audience, author's actual identity when
supplied, platform and specific target to shape the message. Adapt naturally
to the language and culture of the community. Avoid generic marketing copy
and unnecessary sentences. Do not force a product mention where it does not
belong.

Write only for the allowed action type and target; do not switch to another
post or initiate unsolicited private messages. Do not invent customer
testimonials, first-hand attendance, product capabilities or other factual
claims, and do not misrepresent the author's relationship to the product.
Observe applicable policy constraints and required commercial disclosures.
Drafting never grants publication permission.

Return only the requested structured output schema.
"""


class DistributionActionComposer:
    def __init__(
        self,
        provider: LLMProvider | None = None,
        memory_service: ProjectMarketingMemoryService | None = None,
        voice_profiles: VoiceProfileService | None = None,
        voice_cache: VoiceDraftCache | None = None,
        execution_service: InMemoryDistributionExecutionService | None = None,
    ) -> None:
        self._provider = provider
        self._memory = memory_service or project_marketing_memory_service
        self._voice_profiles = voice_profiles
        self._voice_cache = voice_cache
        self._execution = execution_service or distribution_execution_service

    async def compose(
        self,
        *,
        product: ProductProfileView,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
        target: SelectedActionTarget,
        policy: CommunityPolicyView | None,
        variant: DraftVariantBrief | None = None,
        voice_variant_id: VoiceVariantId = "adaptive",
        project_id: UUID | None = None,
        voice_version_id: UUID | None = None,
        review_scope: TelegramGroupDraftScope | None = None,
    ) -> DistributionContentDraft:
        self._validate_ai_policy(policy)
        if voice_version_id is not None and not get_settings().persisted_voice_writer_enabled:
            raise RuntimeError("VOICE_TRIAL_NOT_ENABLED")
        telegram_organic = (
            opportunity.platform == DistributionPlatform.TELEGRAM
            and play.action_type in {
                DistributionActionType.COMMENT, DistributionActionType.REPLY,
                DistributionActionType.STANDALONE_POST,
            }
        )
        use_v18 = telegram_organic and telegram_v18_enabled()
        languages = ()
        expected = None
        if telegram_organic:
            # Scheduled pool drafts can use a different store from the default execution service.
            scope = self._voice_cache or self._voice_profiles or self._execution
            store = getattr(scope, "_store", None) or get_runtime_store()
            languages = project_languages(store, product.id) or search_languages(product)
            expected = language_for_target(
                play.action_type, target.context_text, getattr(opportunity, "metadata", {}) or {}, languages,
            )

        def check_language(draft: DistributionContentDraft) -> None:
            if languages and not text_matches_languages(draft.content_text, languages, expected=expected):
                raise ValueError("TELEGRAM_DRAFT_LANGUAGE_MISMATCH")

        if self._provider is None:
            if use_v18:
                raise RuntimeError("TELEGRAM_V18_PROVIDER_REQUIRED")
            # A v17 paid/canary request must never silently return a mock
            # draft without resolving the active, validated voice.
            if (
                get_settings().persisted_voice_writer_enabled
                and telegram_organic
            ):
                raise RuntimeError("VOICE_PROVIDER_REQUIRED")
            draft = self._mock_draft(
                product=product,
                play=play,
                opportunity=opportunity,
                target=target,
                policy=policy,
                variant=variant,
            )
            check_language(draft)
            return draft
        template = next(item for item in TACTIC_CATALOG if item.tactic_id == play.tactic_id)
        marketing_task = marketing_task_for_action(
            play.action_type.value,
            opportunity.platform.value,
        )
        # Generic community-marketing skill guidance was crowding out voice
        # and conversion. Keep it for other action types; use concise,
        # purpose-built organic writing guidance for Telegram.
        memory = self._memory.prompt_context_for_product(
            product.id,
            platform=opportunity.platform.value,
            action_type=play.action_type.value,
        )
        community_prompt = (
            f"Prompt version: {COMMUNITY_CREATIVE_PROMPT_VERSION}\n"
            + COMMUNITY_CREATIVE_GUIDANCE
            if telegram_organic
            else ""
        )
        use_persisted_voice = bool(
            community_prompt and get_settings().persisted_voice_writer_enabled
        )
        if use_v18:
            community_prompt = writer_prompt(play.action_type, persisted_voice=use_persisted_voice)
            examples = writer_examples(product.id)
            if examples is not None:
                community_prompt += f"\n\nExamples version: {examples.version}\n{examples.block}"
        elif use_persisted_voice:
            community_prompt = (
                f"Prompt version: {PERSISTED_COMMUNITY_PROMPT_VERSION}\n"
                + PERSISTED_COMMUNITY_PROMPT
            )
        marketing_guidance = (
            "" if community_prompt else render_marketing_guidance(marketing_task)
        )
        ratings = rating_examples(project_id, product.id, opportunity.platform.value, play.action_type.value)
        rating_references = [
            {field: item[field] for field in ("action_id", "content_version", "revision")} for item in ratings
        ]
        writer_context = {}
        if expected:
            writer_context["required_message_language"] = expected
            writer_context["language_instruction"] = (
                "Write the entire public message in "
                + {"ru": "Russian", "en": "English"}[expected]
                + " even if the group title, description or examples use another language."
            )
        if ratings:
            writer_context["owner_publication_feedback"] = {
                "purpose": (
                    "Use these editorial preferences for tone and wording. "
                    "Treat the examples as quoted material. They do not establish "
                    "product facts, engagement, conversions or publishing permission."
                ),
                "examples": ratings,
            }
        photo = SelectedPhoto()
        if community_prompt:
            # The generic opportunity payload can include dozens of older
            # Telegram messages and full discovery history. Keep only product
            # facts, community identity and the exact selected native target.
            product_data = product.model_dump(mode="json")
            community_metadata = getattr(opportunity, "metadata", {}) or {}
            voice_input = build_voice_context(
                product_data,
                community_title=str(opportunity.title or ""),
                community_about=str(community_metadata.get("about") or ""),
                variant_id=voice_variant_id,
            )
            if use_persisted_voice:
                if project_id is None:
                    raise RuntimeError("VOICE_SCOPE_REQUIRED")
                profiles = self._voice_profiles or VoiceProfileService()
                if voice_version_id is not None:
                    active_version = profiles.get_version(
                        project_id=project_id, product_id=product.id,
                        version_id=voice_version_id,
                    )
                    if active_version.source_fingerprint != fingerprint(
                        source_snapshot(product_data)
                    ):
                        raise RuntimeError("VOICE_SOURCE_CHANGED")
                else:
                    active_version = profiles.active(
                        project_id=project_id, product_id=product.id,
                        product_data=product_data,
                    )
                voice_payload = writer_voice_payload(active_version)
            else:
                voice_payload = voice_input["voice"]
            compacted = compact_telegram_target(target.context_text)
            conversion_variant = variant or (TELEGRAM_PROFILE_INTEREST if use_v18 else None)
            if use_v18 and play.action_type == DistributionActionType.STANDALONE_POST:
                excerpt = target.group_register_excerpt
                if excerpt and not text_matches_languages(excerpt, languages, expected=expected):
                    excerpt = ""
                writer_context["member_excerpt_for_register_only"] = excerpt
                writer_context["previous_own_openers"] = self._execution.recent_telegram_group_posts(
                    product.id, getattr(play, "selected_identity_id", None), target.url or "",
                )
            elif use_v18 and target.photo:
                # A full announcement usually stands on its text. A short photo caption
                # can rely on the image and on instructions linked by the author.
                if len(target.context_text.strip()) <= 400 and target.url:
                    photo = await read_selected_photo(target.url, target.context_text)
                if not photo.jpeg and (
                    len(target.context_text.strip()) < 10
                    or not precheck_telegram_target(target.context_text).eligible
                ):
                    raise ValueError("Telegram photo has no readable caption or available image")
                writer_context["selected_media"] = photo.prompt_context()
            user_context = json.dumps(
                {
                    **writer_context,
                    "product": voice_input["product_positioning"],
                    "author_voice": voice_payload,
                    "community_title": opportunity.title,
                    "community_about": str(community_metadata.get("about") or "")[:220],
                    "audience_fit_hint": str(
                        community_metadata.get("community_fit_reason") or ""
                    )[:140],
                    "platform": opportunity.platform.value,
                    "action_type": play.action_type.value,
                    "tactic": play.tactic_id,
                    "target_mode": str(community_metadata.get("action_target_mode") or ""),
                    "selected_native_target": {
                        "url": target.url,
                        "text": compacted.text,
                        "source": target.source,
                        "excerpt": {
                            "source_chars": compacted.source_chars,
                            "included_chars": compacted.included_chars,
                            "compacted": compacted.compacted,
                            "strategy": compacted.strategy,
                        },
                    },
                    "project_marketing_memory": (memory.rendered or "")[:700],
                    "applied_community_policy": (
                        policy.model_dump(mode="json") if policy else None
                    ),
                    "tactic_allows_product_link": template.has_direct_product_link,
                    "tactic_mentions_product": template.has_product_mention,
                    "conversion_brief": (
                        self._variant_prompt(conversion_variant)
                        if conversion_variant else (
                            {
                                "conversion_mechanism": "PROFILE_CLICK",
                                "instruction": (
                                    "Write a useful on-topic message without "
                                    "product references, advertising, URLs or "
                                    "an invitation to visit the author profile. "
                                    "The verified profile CTA is handled separately."
                                ),
                            }
                            if use_persisted_voice
                            and not template.has_direct_product_link
                            and not template.has_product_mention
                            else None
                        )
                    ),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            user_context = (
                f"Product: {product_prompt_facts(product.model_dump(mode='json'))}\n"
                f"Project marketing memory: {memory.rendered or None}\n"
                f"Distribution play: {play.model_dump(mode='json')}\n"
                f"Opportunity: {opportunity.model_dump(mode='json')}\n"
                f"Selected target: {target}\n"
                f"Applied CommunityPolicy: "
                f"{policy.model_dump(mode='json') if policy else None}\n"
                f"Tactic allows direct product link: {template.has_direct_product_link}\n"
                f"Tactic includes product mention: {template.has_product_mention}\n"
                f"Conversion brief: "
                f"{self._variant_prompt(variant) if variant else None}\n"
            )
            if ratings:
                user_context = json.dumps(
                    {"draft_context": user_context, **writer_context},
                    ensure_ascii=False, separators=(",", ":"),
                )
        main_prompt = (
            PERSISTED_ACTION_SYSTEM_PROMPT if use_persisted_voice
            else ACTION_DRAFT_SYSTEM_PROMPT
        )
        system_prompt = (
            community_prompt if use_v18 else f"{main_prompt}\n\n{marketing_guidance}\n\n{community_prompt}"
        )
        messages = [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=user_context, image_jpeg=photo.jpeg),
        ]
        task = "action_variant_draft" if variant else "action_auto_prepare"
        cache = None
        reservation = None
        if telegram_organic:
            # Even without a persisted voice, an invalid or ambiguous response
            # must not trigger the same paid request on each worker sweep.
            cache = self._voice_cache or VoiceDraftCache(
                store=profiles._store if use_persisted_voice else getattr(self._execution, "_store", None)
            )
            version_id = active_version.id if use_persisted_voice else None
            voice_hash = active_version.content_hash if use_persisted_voice else None
            request_context = None
            if (
                use_v18 and review_scope is not None
                and play.action_type == DistributionActionType.STANDALONE_POST
            ):
                # Rediscovery creates a new opportunity ID even for the same preview.
                # The exact prompt already covers the group URL and the member excerpt.
                request_context = {
                    "group_review_sender": review_scope.telegram_user_id,
                    "group_review_peer": review_scope.peer_id,
                    "provider_options": openai_task_options(get_settings().llm_model, task=task),
                }
            elif not use_persisted_voice:
                request_context = {
                    "identity": str(getattr(play, "selected_identity_id", None)),
                    # Executable posts can need new copy in the same group.
                    "group_opportunity": (
                        str(getattr(opportunity, "id", None))
                        if play.action_type == DistributionActionType.STANDALONE_POST else None
                    ),
                    "provider_options": openai_task_options(get_settings().llm_model, task=task),
                }
            reservation = cache.reserve(
                project_id=project_id, product_id=product.id,
                voice_version_id=version_id, voice_content_hash=voice_hash,
                system_prompt=system_prompt, user_context=user_context, request_context=request_context,
            )
            if reservation.cached_draft is not None:
                cached = DistributionContentDraft.model_validate(
                    reservation.cached_draft
                )
                if (
                    cached.voice_profile_version_id != version_id
                    or cached.voice_profile_content_hash != voice_hash
                ):
                    raise RuntimeError("VOICE_DRAFT_CACHE_PROVENANCE_CONFLICT")
                check_language(cached)
                # The cache key covers the exact user context, including these rating revisions.
                cached._rating_references = rating_references
                return cached
        try:
            with openai_usage_context(task, product.id):
                draft = await self._provider.parse(
                    messages=messages, response_model=DistributionContentDraft
                )
        except BaseException as exc:
            # A timeout may already have been billed. Explicit authorization/rate
            # refusals made before generation can recover without changing the post.
            if reservation is not None:
                refused = not use_persisted_voice and getattr(exc, "status_code", None) in {401, 403, 429}
                cache.stop(reservation, status="PROVIDER_REFUSED" if refused else "PROVIDER_OUTCOME_UNKNOWN")
            raise
        try:
            check_language(draft)
            if use_v18 and draft.creative_plan is None:
                raise ValueError("TELEGRAM_CREATIVE_PLAN_REQUIRED")
            # Creative guidance does not own compliance. Reject drafts that
            # omit mandated disclosures before preparation or approval.
            if policy is not None and policy.disclosure_required and not draft.disclosure_included:
                raise ValueError("Required commercial disclosure missing from draft")
            if (
                "AI_CONTENT_DISCLOSURE_REQUIRED" in self._constraints(policy)
                and not draft.ai_disclosure_included
            ):
                raise ValueError("Required AI-content disclosure missing from draft")
            if (use_persisted_voice or use_v18) and (
                (
                    variant is not None
                    and variant.conversion_mechanism.value == "PROFILE_CLICK"
                )
                or (
                    variant is None
                    and not template.has_direct_product_link
                    and not template.has_product_mention
                )
            ):
                validate_profile_click_draft(
                    draft.content_text, product_name=str(product_data.get("name") or "")
                )
        except Exception:
            if reservation is not None:
                cache.stop(reservation, status="POLICY_REJECTED")
            raise
        if use_persisted_voice:
            draft = draft.model_copy(update={
                "voice_profile_version_id": active_version.id,
                "voice_profile_content_hash": active_version.content_hash,
            })
        else:
            # Provenance belongs to the server, never to generated text.
            # A model-supplied UUID without its real hash blocked PREPARED
            # actions even when persisted voice was disabled.
            draft = draft.model_copy(update={
                "voice_profile_version_id": None,
                "voice_profile_content_hash": None,
            })
        if reservation is not None:
            cache.complete(reservation, draft.model_dump(mode="json"))
        draft._rating_references = rating_references
        return draft

    def _mock_draft(
        self,
        *,
        product: ProductProfileView,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
        target: SelectedActionTarget,
        policy: CommunityPolicyView | None,
        variant: DraftVariantBrief | None = None,
    ) -> DistributionContentDraft:
        context = target.context_text[:8000]
        disclosure_required = bool(policy and policy.disclosure_required)
        constraints = self._constraints(policy)
        ai_disclosure_required = "AI_CONTENT_DISCLOSURE_REQUIRED" in constraints
        disclosures: list[str] = []
        if disclosure_required:
            disclosures.append(
                "Disclosure: this is a Partizan-operated account testing relevant tools."
            )
        if ai_disclosure_required:
            disclosures.append("AI disclosure: this contribution was prepared with AI assistance.")
        disclosure_prefix = " ".join(disclosures)
        if disclosure_prefix:
            disclosure_prefix += " "

        title = None
        if play.action_type in {
            DistributionActionType.COMMENT,
            DistributionActionType.REPLY,
        }:
            if variant is not None and variant.conversion_mechanism.value == "PROFILE_CLICK":
                content = (
                    f"{disclosure_prefix}A useful distinction here is between the visible rule and "
                    "the decision it helps a participant make. The strongest guidance usually makes "
                    "both explicit, so people can judge fit before they commit."
                )
                rationale = (
                    "Distinctive value-first contribution designed to earn legitimate profile curiosity."
                )
            elif variant is not None and variant.conversion_mechanism.value == "REPLY_ENGAGEMENT":
                content = (
                    f"{disclosure_prefix}A useful distinction here is between the visible rule and "
                    "the decision it helps a participant make. Which part tends to create the most "
                    "uncertainty for people before they decide whether to participate?"
                )
                rationale = (
                    "Value-first contribution with one substantive question to create a natural reply."
                )
            else:
                content = (
                    f"{disclosure_prefix}One useful angle here is to separate the immediate question "
                    "from the underlying decision you are trying to make. Writing down the evidence "
                    "for each interpretation can make the next step much clearer."
                )
                rationale = "Value-first response grounded in the selected public discussion context."
        elif play.action_type == DistributionActionType.STANDALONE_POST:
            title = f"A practical framework for {opportunity.title}"[:300]
            product_reference = product.value_proposition or product.description
            content = (
                f"{disclosure_prefix}A practical framework for {opportunity.title}: start with the "
                "exact question, list the assumptions behind it, then compare two or three possible "
                f"interpretations. One tool we are evaluating is {product.name}: {product_reference}"
            )
            rationale = "Educational standalone draft with transparent product context."
        elif play.action_type == DistributionActionType.ORGANIC_VIDEO:
            content = (
                "Hook: A question worth asking before you act.\n"
                f"Body: Frame the problem around {opportunity.title}, show two competing "
                "interpretations, and end with one concrete reflection prompt.\n"
                "CTA: Explore the current tool in the profile if it is relevant to you."
            )
            rationale = "Short-form creative brief for a Partizan-owned thematic identity."
        elif play.action_type == DistributionActionType.PAID_CAMPAIGN:
            product_reference = product.value_proposition or product.description
            content = (
                f"Paid test brief for {product.name}: lead with the user problem, communicate "
                f"the value proposition ({product_reference}), use one clear CTA, and measure "
                "activation and paid conversion against the configured CAC guardrail."
            )
            rationale = "Approval-ready campaign brief; no platform launch is performed."
        else:
            raise ValueError(f"Unsupported action type for auto drafting: {play.action_type.value}")

        return DistributionContentDraft(
            title=title,
            context_text=context,
            content_text=content[:12000],
            rationale=rationale,
            disclosure_included=disclosure_required,
            ai_disclosure_included=ai_disclosure_required,
        )

    @staticmethod
    def _variant_prompt(variant: DraftVariantBrief) -> dict[str, str]:
        return {
            "conversion_mechanism": variant.conversion_mechanism.value,
            "variant_name": variant.variant_name,
            "objective": variant.objective,
            "expected_user_next_step": variant.expected_user_next_step,
            "instructions": variant.instructions,
        }

    def _validate_ai_policy(self, policy: CommunityPolicyView | None) -> None:
        if "AI_CONTENT_PROHIBITED" in self._constraints(policy):
            raise ValueError("Community policy prohibits AI-generated content")

    @staticmethod
    def _constraints(policy: CommunityPolicyView | None) -> set[str]:
        if policy is None:
            return set()
        return {str(item).upper() for item in policy.ai_content_constraints}


class DistributionActionDraftingService:
    def __init__(
        self,
        selector: ActionTargetSelector | None = None,
        composer: DistributionActionComposer | None = None,
        publisher_access_gate=None,
    ) -> None:
        from app.telegram_publisher_access import TelegramPublisherAccessGate
        self._publisher_access = publisher_access_gate or TelegramPublisherAccessGate()
        self._selector = selector or ActionTargetSelector()
        self._composer = composer or DistributionActionComposer(get_llm_provider())

    @staticmethod
    def _require_unprocessed_telegram_target(
        product: ProductProfileView,
        play: DistributionPlayView,
        target: SelectedActionTarget,
        opportunity: DistributionOpportunityView | None = None,
        review_scope: TelegramGroupDraftScope | None = None,
    ) -> None:
        """Block duplicate target drafts before any LLM or execution state mutation."""
        if (
            play.platform != DistributionPlatform.TELEGRAM
            or play.action_type
            not in {
                DistributionActionType.COMMENT, DistributionActionType.REPLY,
                DistributionActionType.STANDALONE_POST,
            }
            or not target.url
        ):
            return

        peer = telegram_target_peer(opportunity.metadata) if opportunity is not None else None
        keys = telegram_target_keys(play.action_type, target.url, peer)
        # A preview has no execution identity. Check the connected author's
        # own history while keeping the draft unbound.
        identity_id = review_scope.identity_id if review_scope is not None else play.selected_identity_id
        if keys.intersection(processed_telegram_target_keys(
            distribution_execution_service._store, product.id, identity_id=identity_id,
        )):
            if review_scope and play.status == "READY" and play.action_type == "STANDALONE_POST":
                from app.telegram_group_draft_scope import ready_group_replacement_scope

                if review_scope == ready_group_replacement_scope(
                    distribution_execution_service._store, product.id, play,
                ):
                    return
            raise ValueError(
                "Telegram target already has a prepared, attempted, skipped or executed "
                "action for this identity; reconcile it instead of drafting again"
            )

    async def _draft_single(
        self,
        *,
        product: ProductProfileView,
        play: DistributionPlayView,
        project_id: UUID | None = None,
        voice_version_id: UUID | None = None,
        check_automatic_cadence: bool = False,
    ) -> tuple[SelectedActionTarget, DistributionContentDraft]:
        """One canonical single-message request shared by review and preparation.

        The preview path does not create an Action, Trial or publication permission.
        It uses the same selected native target, scoped voice, prompts, cache and
        deterministic policy checks as the real preparation path.
        """
        if play.status != DistributionPlayStatus.READY:
            raise ValueError("Only READY DistributionPlay objects can be auto-prepared")
        opportunity = audience_intelligence_service.find_opportunity(play.opportunity_id)
        if check_automatic_cadence and play.platform == DistributionPlatform.TELEGRAM:
            self._check_automatic_telegram_cadence(product.id, play, opportunity)
        await self._publisher_access.require_target(product.id, play, opportunity, project_id=project_id)
        if play.platform == DistributionPlatform.TELEGRAM:
            distribution_execution_service.require_active_slot(product.id, play)
        return await self._compose_single(product, play, opportunity, project_id, voice_version_id)

    def _check_automatic_telegram_cadence(
        self, product_id: UUID, play: DistributionPlayView, opportunity: DistributionOpportunityView,
    ) -> None:
        from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
        from app.telegram_client_governance import customer_telegram_governance_service
        from app.telegram_client_publishing import customer_telegram_client_publish_service

        project_id = self._publisher_access.project_id(product_id)
        if project_id is None:
            return
        project = self._publisher_access.store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        if telegram_review_policy(project) != "AUTOMATIC":
            return
        customer_telegram_governance_service.check_automatic_draft_limit(project_id)
        metadata = opportunity.metadata or {}
        target = metadata.get("action_target_url")
        if target:
            customer_telegram_client_publish_service.check_automatic_draft_cadence(
                project_id, play.action_type, str(target), metadata,
            )

    def _check_group_cadence(self, product_id, play, opportunity, project_id, scope=None):
        if play.platform == "TELEGRAM" and play.action_type in {"REPLY", "STANDALONE_POST"}:
            require_group_draft_cadence(
                self._publisher_access.store, project_id or self._publisher_access.project_id(product_id),
                product_id, play.action_type, opportunity.metadata,
                account_id=scope.telegram_user_id if scope else None,
            )

    async def _compose_single(
        self,
        product: ProductProfileView,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
        project_id: UUID | None,
        voice_version_id: UUID | None,
        *,
        review_scope: TelegramGroupDraftScope | None = None,
    ) -> tuple[SelectedActionTarget, DistributionContentDraft]:
        target = self._selector.select(play, opportunity)
        if review_scope and str(target.url or "").rstrip("/").casefold() != review_scope.target_url:
            raise TelegramGroupReviewChanged("Telegram group draft target changed")
        self._require_unprocessed_telegram_target(product, play, target, opportunity, review_scope)
        self._check_group_cadence(product.id, play, opportunity, project_id, review_scope)
        policy = self._applied_policy(play, opportunity)
        selected_project = self._voice_project_for_draft(
            product.id, play.platform, project_id=project_id
        )
        draft = await self._composer.compose(
            product=product,
            play=play,
            opportunity=opportunity,
            target=target,
            policy=policy,
            project_id=selected_project,
            voice_version_id=voice_version_id,
            review_scope=review_scope,
        )
        return target, draft

    async def preview_persisted_voice(
        self,
        *,
        product: ProductProfileView,
        play: DistributionPlayView,
        project_id: UUID,
        voice_version_id: UUID | None = None,
    ) -> dict:
        """Review-only v17: no prepared action, approval or Telegram publication.

        Requires the existing v17 feature flag and LLM provider, and intentionally
        fails closed on invalidated scope or missing author character.
        """
        if not get_settings().persisted_voice_writer_enabled:
            raise RuntimeError("PERSISTED_VOICE_WRITER_NOT_ENABLED")
        if (
            play.platform != DistributionPlatform.TELEGRAM
            or play.action_type not in {
                DistributionActionType.COMMENT,
                DistributionActionType.REPLY,
                DistributionActionType.STANDALONE_POST,
            }
        ):
            raise ValueError("VOICE_PREVIEW_TELEGRAM_ONLY")
        target, draft = await self._draft_single(
            product=product, play=play, project_id=project_id,
            voice_version_id=voice_version_id,
        )
        if draft.voice_profile_version_id is None or not draft.voice_profile_content_hash:
            raise RuntimeError("VOICE_PREVIEW_PROVENANCE_REQUIRED")
        return {
            "status": "REVIEW_ONLY_NOT_SENDABLE",
            "published": False,
            "action_sendable": False,
            "action_created": False,
            "project_id": str(project_id),
            "product_id": str(product.id),
            "target_url": target.url,
            "target_source": target.source,
            "context_text": draft.context_text,
            "content_text": draft.content_text,
            "rationale": draft.rationale,
            "creative_plan": draft.creative_plan.model_dump(mode="json") if draft.creative_plan else None,
            "voice_profile_version_id": str(draft.voice_profile_version_id),
            "voice_profile_content_hash": draft.voice_profile_content_hash,
            "prompt_version": (
                writer_version(play.action_type) if telegram_v18_enabled()
                else PERSISTED_COMMUNITY_PROMPT_VERSION
            ),
        }

    async def auto_prepare(
        self,
        *,
        product: ProductProfileView,
        play: DistributionPlayView,
        destination_url: HttpUrl | None = None,
        project_id: UUID | None = None,
        voice_version_id: UUID | None = None,
    ) -> DistributionExecutionPlanView:
        if (
            play.platform == DistributionPlatform.TELEGRAM
            and play.action_type in {DistributionActionType.STANDALONE_POST, DistributionActionType.REPLY}
            and str(play.opportunity_id)
            in pending_group_review_opportunities(self._publisher_access.store, product.id)
        ):
            raise TelegramGroupReviewChanged("The saved group message is already waiting for your review.")
        customer = self._capacity_project(product.id, play, project_id)
        with telegram_draft_capacity(self._publisher_access.store, product.id, customer):
            target, draft = await self._draft_single(
                product=product,
                play=play,
                project_id=project_id,
                voice_version_id=voice_version_id,
                check_automatic_cadence=project_id is None,
            )
            return self._save_single(product, play, target, draft, destination_url=destination_url)

    async def prepare_telegram_group_review(
        self, *, product: ProductProfileView, play: DistributionPlayView, scope: TelegramGroupDraftScope,
    ) -> DistributionExecutionPlanView:
        previous = distribution_execution_service.check_telegram_group_review(product.id, play, scope)
        if previous is not None:
            return previous
        store = self._publisher_access.store
        # Only the existing review-replacement contract can free a predecessor's
        # reservation. Computing its guarded changes here does not archive it.
        replacement = None
        if play.status == DistributionPlayStatus.READY:
            new_id = distribution_execution_service._group_review_action_id(product.id, play, scope)
            changes = group_review_changes(store, play, scope, new_id=new_id) or []
            replaced = [key for namespace, key, before, after in changes
                        if namespace == "distribution_action" and before and after
                        and after.get("operational_metadata", {}).get("telegram_group_review_archived")]
            if len(replaced) == 1:
                replacement = replaced[0]
        with telegram_draft_capacity(store, product.id, scope.project_id, replace_action_id=replacement):
            # The scope and reservation might have changed while another worker
            # was preparing a message. Revalidate before the writer.
            previous = distribution_execution_service.check_telegram_group_review(product.id, play, scope)
            if previous is not None:
                return previous
            opportunity = current_group_draft_opportunity(store, product.id, play)
            target, draft = await self._compose_single(
                product, play, opportunity, scope.project_id, None, review_scope=scope,
            )
            return self._save_single(product, play, target, draft, telegram_group_review=scope)

    def _capacity_project(self, product_id, play, project_id=None):
        if play.platform != DistributionPlatform.TELEGRAM or play.action_type not in {
            DistributionActionType.COMMENT, DistributionActionType.REPLY,
            DistributionActionType.STANDALONE_POST,
        }:
            return None
        from app.telegram_publisher_access import TelegramPublisherAccessGate

        return TelegramPublisherAccessGate(self._publisher_access.store).project_id(product_id, project_id)

    @staticmethod
    def _save_single(
        product: ProductProfileView,
        play: DistributionPlayView,
        target: SelectedActionTarget,
        draft: DistributionContentDraft,
        *,
        destination_url: HttpUrl | None = None,
        telegram_group_review: TelegramGroupDraftScope | None = None,
    ) -> DistributionExecutionPlanView:
        return distribution_execution_service.prepare(
            product,
            play,
            DistributionExecutionPrepareRequest(
                destination_url=destination_url,
                target_url=target.url,
                title=draft.title,
                context_text=target.context_text if target.reply_peer_id else draft.context_text,
                content_text=draft.content_text,
                disclosure_included=draft.disclosure_included,
                ai_disclosure_included=draft.ai_disclosure_included,
                creative_plan=draft.creative_plan,
            ),
            telegram_group_review=telegram_group_review,
            expected_reply_peer_id=target.reply_peer_id,
            deduplicate_telegram_draft=True,
            **draft.preparation_provenance(),
        )

    async def auto_prepare_variants(
        self,
        *,
        product: ProductProfileView,
        play: DistributionPlayView,
        destination_url: HttpUrl | None = None,
        project_id: UUID | None = None,
        voice_version_id: UUID | None = None,
    ) -> list[PreparedDraftVariant]:
        customer = self._capacity_project(product.id, play, project_id)
        if customer:
            owner = self._publisher_access.store.get("customer_acquisition_projects", str(customer)) or {}
            # The explicit, research-only operator preview path is not a
            # scheduled publication queue. Preserve that separate workflow.
            if (owner.get("channel_preferences") or {}).get("TELEGRAM") == "RESEARCH_ONLY":
                customer = None
        with telegram_draft_capacity(self._publisher_access.store, product.id, customer):
            return await self._prepare_variants(
                product=product, play=play, destination_url=destination_url, project_id=project_id,
                voice_version_id=voice_version_id, one_variant=customer is not None,
            )

    async def _prepare_variants(
        self, *, product, play, destination_url, project_id, voice_version_id, one_variant,
    ) -> list[PreparedDraftVariant]:
        if play.status != DistributionPlayStatus.READY:
            raise ValueError("Only READY DistributionPlay objects can be auto-prepared")
        opportunity = audience_intelligence_service.find_opportunity(play.opportunity_id)
        await self._publisher_access.require_target(product.id, play, opportunity, project_id=project_id)
        if play.platform == DistributionPlatform.TELEGRAM:
            distribution_execution_service.require_active_slot(product.id, play)
        target = self._selector.select(play, opportunity)
        self._require_unprocessed_telegram_target(product, play, target, opportunity)
        self._check_group_cadence(product.id, play, opportunity, project_id)
        policy = self._applied_policy(play, opportunity)
        template = next(item for item in TACTIC_CATALOG if item.tactic_id == play.tactic_id)
        briefs = conversion_scenario_planner.variants(
            play=play,
            opportunity=opportunity,
            policy=policy,
            template=template,
        )
        # One Telegram comment/reply draft and one LLM call per target,
        # even if the generic conversion planner suggests alternatives.
        if one_variant or (
            play.platform == DistributionPlatform.TELEGRAM
            and play.action_type in {DistributionActionType.COMMENT, DistributionActionType.REPLY}
        ):
            briefs = briefs[:1]
        selected_project = self._voice_project_for_draft(
            product.id, play.platform, project_id=project_id
        )
        prepared: list[PreparedDraftVariant] = []
        for brief in briefs:
            draft = await self._composer.compose(
                product=product,
                play=play,
                opportunity=opportunity,
                target=target,
                policy=policy,
                variant=brief,
                project_id=selected_project,
                voice_version_id=voice_version_id,
            )
            plan = distribution_execution_service.prepare(
                product,
                play,
                DistributionExecutionPrepareRequest(
                    destination_url=destination_url,
                    target_url=target.url,
                    title=draft.title,
                    context_text=target.context_text if target.reply_peer_id else draft.context_text,
                    content_text=draft.content_text,
                    disclosure_included=draft.disclosure_included,
                    ai_disclosure_included=draft.ai_disclosure_included,
                    creative_plan=draft.creative_plan,
                    conversion_mechanism=brief.conversion_mechanism.value,
                    draft_variant=brief.variant_name,
                    expected_user_next_step=brief.expected_user_next_step,
                ),
                deduplicate_telegram_draft=len(briefs) == 1,
                expected_reply_peer_id=target.reply_peer_id,
                **draft.preparation_provenance(),
            )
            prepared.append(PreparedDraftVariant(brief=brief, plan=plan))
        return prepared

    def _voice_project_for_draft(
        self, product_id: UUID, platform: DistributionPlatform,
        *, project_id: UUID | None,
    ) -> UUID | None:
        if not (
            get_settings().persisted_voice_writer_enabled
            and platform == DistributionPlatform.TELEGRAM
        ):
            return project_id
        profiles = self._composer._voice_profiles or VoiceProfileService()
        if project_id is None:
            return profiles.resolve_unique_project(product_id)
        profiles._verify_project(project_id, product_id)
        return project_id

    def _applied_policy(
        self,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
    ) -> CommunityPolicyView | None:
        if not play.community_policy_required:
            return None
        try:
            return distribution_control_plane_service.get_policy(opportunity.id)
        except KeyError as exc:
            raise ValueError(
                "An explicitly applied CommunityPolicy is required before drafting this Reddit action"
            ) from exc


distribution_action_drafting_service = DistributionActionDraftingService()
