"""Reproduce diagram handoff gaps offline; assertions describe the audited state.

Run only with mock LLM and memory storage. Providers, membership and publishing
are synthetic. This is a diagnostic, not acceptance of the observed behaviour.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings

if get_settings().runtime_storage != "memory" or get_settings().llm_provider != "mock":
    raise RuntimeError("OFFLINE_MOCK_MEMORY_ONLY")

from app.action_drafting import (
    DistributionActionComposer,
    DistributionActionDraftingService,
    SelectedActionTarget,
)
from app.autonomous_growth import AutonomousGrowthSweepService
from app.autonomy_schemas import AutonomyDecision
from app.distribution_play_planner import DistributionPlayPlanner
from app.distribution_play_schemas import DistributionPlayStatus
from app.distribution_types import (
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_execution import CustomerTelegramAutonomousExecutionService
from app.telegram_profile_conversion_pack import (
    TelegramProfileConversionPackService,
    TelegramProfilePackCreateRequest,
    TelegramProfilePackError,
)
from app.voice_profiles import VoiceProfileService

ICP_MARKER = "RANKED_ICP_UNIQUE_AUDIENCE_8E0D"


def product_data():
    return {
        "name": "Conversation Agent",
        "description": "An interactive AI companion for adults who enjoy conversation.",
        "value_proposition": "Conversation with a consistent AI character",
        "known_audience": ["Adults who enjoy playful conversation"],
        "product_type": "AI companion",
    }


class VoiceRecorder:
    messages = None

    async def parse(self, messages, response_model):
        self.messages = messages
        return response_model(
            character_summary="A confident and observant conversationalist with understated humour.",
            default_tone="Calm, quick-witted and responsive to the discussion.",
            speech_traits=["Uses short sentences", "Reacts to concrete details"],
            adaptation_rules=["Adapt wording to the discussion", "Keep serious topics grounded"],
            style_instruction=(
                "Speak with quiet confidence and perceptive humour. React to the "
                "specific tension in the selected post. Keep the rhythm compact and "
                "human, occasionally teasing where the context invites it. Maintain "
                "an observant outlook without inventing attendance or experience."
            ),
            derivation_summary="The audience enjoys informal character-based conversation.",
            fact_refs=["product.description", "product.known_audience"],
            examples=[
                {
                    "surface": "CHANNEL_COMMENT",
                    "context": "A dress-code post",
                    "message": "The dress code seems to be the main event.",
                },
                {
                    "surface": "GROUP_REPLY",
                    "context": "A joke about a long queue",
                    "message": "The queue has formed its own club.",
                },
            ],
        )


async def probe_voice():
    store = MemoryRuntimeStateStore()
    project_id, product_id = uuid4(), uuid4()
    store.put(
        "customer_acquisition_projects",
        str(project_id),
        {
            "id": str(project_id),
            "product_id": str(product_id),
        },
    )
    store.put(
        "icp_generation",
        str(product_id),
        {
            "product_id": str(product_id),
            "icps": [{"rank": 1, "title": ICP_MARKER}],
        },
    )
    service = VoiceProfileService(store)
    job = service.reserve_initial(
        project_id=project_id,
        product_id=product_id,
        product_data=product_data(),
    )
    provider = VoiceRecorder()
    await service.generate_reserved(job.id, provider=provider, allow_llm_call=True)
    sent = provider.messages[-1].content
    assert ICP_MARKER not in sent and "Adults who enjoy playful conversation" in sent
    return {
        "id": "C01_ICP_TO_VOICE_NOT_CONNECTED",
        "reproduced": True,
        "observed": "Voice receives product.known_audience, not the stored ranked ICP",
        "voice_request_keys": sorted(json.loads(sent)),
        "ranked_icp_marker_received": False,
        "product_audience_received": True,
    }


class MissingPlan:
    def __init__(self):
        self.calls = []

    async def parse(self, messages, response_model):
        self.calls.append(messages)
        return response_model(
            context_text="A public invitation to an event.",
            content_text="The dress code seems to be the main event.",
            rationale="A direct reaction to the selected post.",
        )


async def probe_writer():
    product_id = uuid4()
    provider = MissingPlan()
    product = NS(id=product_id, model_dump=lambda mode: product_data())
    play = NS(
        id=uuid4(),
        action_type=DistributionActionType.COMMENT,
        tactic_id="telegram_channel_comment",
        selected_identity_id=uuid4(),
        platform=DistributionPlatform.TELEGRAM,
        status=DistributionPlayStatus.READY,
        opportunity_id=uuid4(),
        community_policy_required=False,
    )
    opportunity = NS(
        title="A local community",
        platform=DistributionPlatform.TELEGRAM,
        metadata={"about": "Community events", "action_target_mode": "CHANNEL_COMMENT"},
    )
    target = SelectedActionTarget(
        url="https://t.me/example/12",
        context_text="A dress-code discussion.",
        source="synthetic_selected_native_target",
    )
    memory = NS(prompt_context_for_product=lambda *a, **kw: NS(rendered=""))
    composer = DistributionActionComposer(provider=provider, memory_service=memory)
    service = DistributionActionDraftingService(
        composer=composer,
        selector=NS(select=lambda *args: target),
    )
    prepared = []
    execution = NS(
        list_experiments=lambda *args: [],
        prepare=lambda *a, **kw: prepared.append(True),
    )
    with (
        patch.object(get_settings(), "telegram_writer_v18_enabled", True),
        patch.object(get_settings(), "persisted_voice_writer_enabled", False),
        patch("app.action_drafting.distribution_execution_service", execution),
        patch(
            "app.action_drafting.audience_intelligence_service",
            NS(
                find_opportunity=lambda *args: opportunity,
            ),
        ),
    ):
        errors = []
        for _ in range(2):
            try:
                await service.auto_prepare(product=product, play=play)
            except ValueError as exc:
                errors.append(str(exc))
    assert len(provider.calls) == 2 and not prepared
    assert errors == ["TELEGRAM_CREATIVE_PLAN_REQUIRED"] * 2
    sent = provider.calls[0][-1].content
    payload = json.loads(sent)
    assert "ranked_icp" not in payload and "actual_profile_snapshot" not in payload
    return [
        {
            "id": "C02_WRITER_CONTEXT_INCOMPLETE",
            "reproduced": True,
            "observed": "No ranked ICP or actual profile snapshot field in v18.6 payload",
            "payload_keys": sorted(payload),
            "has_ranked_icp_field": False,
            "has_actual_profile_snapshot_field": False,
            "limitation": (
                "Payload inspection plus source review; "
                "does not test whether generic memory could mention profile details"
            ),
        },
        {
            "id": "C03_REPEATED_PRE_ACTION_FAILURE_CAN_REGENERATE",
            "reproduced": True,
            "observed": "Two separate prepare requests call fake writer twice after missing-plan rejection",
            "fake_provider_calls": len(provider.calls),
            "actions_created": len(prepared),
            "errors": errors,
            "limitation": "No claim of an internal compose retry or a live repeated charge",
        },
    ]


async def probe_join_order():
    events = []
    store = MemoryRuntimeStateStore()
    project_id, product_id, action_id = uuid4(), uuid4(), uuid4()
    store.put(
        "customer_acquisition_projects",
        str(project_id),
        {
            "id": str(project_id),
            "product_id": str(product_id),
            "channel_preferences": {"TELEGRAM": "AUTO"},
        },
    )
    metadata = {
        "native_research_status": "VERIFIED",
        "autonomous_join_recoverable": True,
        "publisher_participation_preflight": {"status": "JOIN_REQUIRED"},
        "surface_capabilities": {"comment": "UNAVAILABLE"},
        "action_target_url": "https://t.me/example/12",
        "action_target_specific": True,
    }
    reasons = DistributionPlayPlanner()._telegram_native_execution_reasons(
        NS(platform=DistributionPlatform.TELEGRAM, metadata=metadata),
        DistributionActionType.COMMENT,
        identity=NS(profile_config={"publisher_mode": "CLIENT_OWNED"}),
    )
    assert not reasons
    plan = NS(
        action=NS(id=action_id, status=DistributionActionStatus.APPROVED),
        experiment=NS(id=uuid4()),
    )
    play = NS(id=uuid4(), platform=DistributionPlatform.TELEGRAM, action_type=DistributionActionType.COMMENT)
    mandate = NS(
        id=uuid4(),
        version=1,
        product_id=product_id,
        allowed_platforms=[play.platform],
        allowed_actions=[play.action_type],
    )

    async def draft(**kwargs):
        events.append("draft_and_prepare")
        return plan

    async def membership(**kwargs):
        events.append("membership_preflight_stub")

    async def publish(*args, **kwargs):
        events.append("publish_stub_blocked")
        raise ValueError("SYNTHETIC_STOP_NO_TELEGRAM_CALL")

    evaluation = NS(mandate_id=mandate.id, mandate_version=1, decision=AutonomyDecision.ALLOW, reasons=[])
    execution = NS(list_experiments=lambda *a: [], get_plan=lambda *a: plan, approve=lambda *a: plan)
    balance = NS(summary=lambda *a: NS(available_usd=100))
    telegram = CustomerTelegramAutonomousExecutionService(store, balance_service=balance)
    sweep = AutonomousGrowthSweepService(
        store=store,
        mandate_service=NS(evaluate=lambda *a: evaluation, get=lambda *a: mandate),
        drafting_service=NS(auto_prepare=draft),
        telegram_execution_service=telegram,
    )
    governance = NS(
        automation_status_internal=lambda *a: NS(status=NS(value="ENABLED"), allow_community_joins=True),
        automated_publish_internal=publish,
    )
    with (
        patch("app.autonomous_growth.product_intake_service", NS(get_product=lambda *a: NS())),
        patch(
            "app.autonomous_growth.distribution_growth_manager_service",
            NS(
                portfolio=lambda *a, **kw: NS(items=[NS(play=play)]),
            ),
        ),
        patch("app.autonomous_growth.distribution_execution_service", execution),
        patch("app.telegram_autonomous_execution.distribution_execution_service", execution),
        patch(
            "app.telegram_autonomous_execution.distribution_analytics_service",
            NS(
                product_analytics=lambda *a: NS(total_costs=NS(distribution_spend=0)),
            ),
        ),
        patch("app.telegram_autonomous_execution.customer_telegram_governance_service", governance),
        patch(
            "app.telegram_autonomous_execution.telegram_autonomous_membership_recovery",
            NS(
                ensure_ready=membership,
            ),
        ),
    ):
        decisions = await sweep._run_product(uuid4(), mandate)
    assert events == ["draft_and_prepare", "membership_preflight_stub", "publish_stub_blocked"]
    assert decisions[0].reasons == ["SYNTHETIC_STOP_NO_TELEGRAM_CALL"]
    return {
        "id": "C04_JOIN_AFTER_DRAFT",
        "reproduced": True,
        "observed": (
            "Recoverable JOIN_REQUIRED passes surface reasons; "
            "autonomous sweep drafts before membership preflight"
        ),
        "surface_gate_reasons": reasons,
        "events": events,
        "limitation": "Actual join and publication were replaced with stubs",
    }


def probe_profile():
    product_id, project_id, action_id, experiment_id = [uuid4() for _ in range(4)]
    action = NS(
        id=action_id,
        platform=DistributionPlatform.TELEGRAM,
        experiment_id=experiment_id,
        status=DistributionActionStatus.APPROVED,
    )
    service = TelegramProfileConversionPackService(
        store=MemoryRuntimeStateStore(),
        funnel_service=NS(get_project_payload=lambda *a: {"product_id": str(product_id)}),
        execution_service=NS(
            get_action=lambda *a: action,
            get_experiment=lambda *a: NS(
                product_id=product_id,
            ),
        ),
        publish_service=NS(),
        mutation_service=NS(),
    )
    request = TelegramProfilePackCreateRequest(
        action_id=action_id,
        name="Synthetic profile",
        bio="https://t.me/example",
        cta_type="TELEGRAM_PUBLIC_LINK",
        cta_value="https://t.me/example",
        story_enabled=True,
    )
    try:
        service.create(project_id, "synthetic-token", request)
    except TelegramProfilePackError as exc:
        error = str(exc)
    else:
        raise AssertionError("Expected the audited stories blocker")
    assert error == "Telegram stories are reserved for the stories rollout"
    assert TelegramProfilePackCreateRequest.model_fields["action_id"].is_required()
    return {
        "id": "C05_PROFILE_PACK_REQUIRES_ACTION_AND_BLOCKS_STORIES",
        "reproduced": True,
        "observed": "Pack accepts caller-written bio/avatar, requires existing Action, rejects story_enabled",
        "action_id_required": True,
        "story_error": error,
        "limitation": "Separate profile mutation and story-publication services still exist",
    }


async def main():
    with patch("socket.socket.connect", side_effect=AssertionError("OFFLINE_ONLY")):
        findings = [await probe_voice(), *(await probe_writer()), await probe_join_order(), probe_profile()]
    print(
        json.dumps(
            {
                "status": "OFFLINE_CONFORMANCE_REPRODUCTIONS_COMPLETE",
                "scope": "Synthetic fixtures, fake providers and isolated memory stores",
                "all_reproduced": all(f["reproduced"] for f in findings),
                "findings": findings,
                "real_llm_calls": 0,
                "telegram_api_calls": 0,
                "production_writes": 0,
                "publications": 0,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
