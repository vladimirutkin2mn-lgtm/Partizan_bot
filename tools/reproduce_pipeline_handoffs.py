"""Behavioral chain diagnostics against checked-out main, using only memory/fakes."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.action_drafting import DistributionActionComposer, SelectedActionTarget
from app.config import get_settings
from app.customer_funnel import CustomerFunnelService
from app.customer_product_rescan import ProductRescanService
from app.customer_schemas import CustomerPreviewRequest
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.icp_service import InMemoryICPService
from app.models import ProductProfileStatus
from app.product_agent import ProductAnalysis
from app.product_intake import InMemoryProductIntakeService
from app.product_source import ProductSourceContext, ProductSourceType
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ICPGenerationResponse, ICPScoreBreakdownView, ICPView, ProductProfileView

ROOT = Path(__file__).resolve().parents[1]


class Recorder:
    def __init__(self):
        self.requests = []

    async def analyze(self, brief, reference_links, **kwargs):
        self.requests.append(brief)
        return ProductAnalysis(
            name="CodeCoach",
            description="Coding practice in an AI chat.",
            problem_or_desire="Practice coding",
            value_proposition="Personal exercises",
            known_audience=["Software developers"],
            product_type="Telegram AI bot",
        )


def profile(product_id):
    return ProductProfileView(
        id=product_id,
        input_brief="An AI coding tutor in a Telegram bot.",
        name="CodeCoach",
        description="An AI coding tutor in a Telegram bot.",
        problem_or_desire="Practice coding",
        value_proposition="Developers receive individual coding exercises and feedback.",
        usp="Personal coding exercises",
        use_cases=["Debugging Python"],
        market="Global",
        language="English",
        price=10,
        pricing_model="Monthly subscription",
        goal="Acquire users",
        budget=20,
        max_cac=None,
        allowed_channels=["TELEGRAM"],
        constraints=[],
        known_audience=["Software developers"],
        known_competitors=[],
        reference_links=["https://t.me/CodeCoachBot"],
        assumptions=[],
        contradictions=[],
        product_type="Telegram AI bot",
        business_model="Subscription",
        customer_hypotheses=["Junior developers"],
        status=ProductProfileStatus.CONFIRMED,
    )


def seed_icps(product_id):
    dimensions = {key: 5 for key in ICPScoreBreakdownView.model_fields}
    items = [
        ICPView(
            id=uuid4(),
            product_id=product_id,
            rank=n,
            title=f"Developer segment {n}",
            description="Software developers practising coding",
            pain="Coding practice gap",
            desired_outcome="Improve programming",
            trigger="Coding interview",
            willingness_to_pay="Hypothesis",
            alternatives=["Coding courses"],
            message_hook="Practise coding",
            score=50,
            score_breakdown=ICPScoreBreakdownView(**dimensions),
            score_explanation="Fixture",
            rationale=["Fixture"],
        )
        for n in range(1, 11)
    ]
    return ICPGenerationResponse(product_id=product_id, generated_count=10, ranked_count=10, icps=items)


async def main():
    findings = []
    store = MemoryRuntimeStateStore()
    capture = Recorder()
    intake = InMemoryProductIntakeService(capture, store=store)
    source = ProductSourceContext(
        source_type=ProductSourceType.WEBSITE,
        source_label="Website",
        link="https://example.com",
        title="Page",
        description="A generic product page.",
        text="A generic public page without the founder's distinctive details.",
        needs_founder_context=False,
        clarification_question=None,
    )

    async def read_source(_):
        return source

    unique = "Founder-only detail: private individual coding feedback, not a news channel."
    with (
        patch("app.customer_funnel.product_intake_service", intake),
        patch(
            "app.customer_funnel.read_public_product_source",
            read_source,
        ),
    ):
        await CustomerFunnelService(store=store, broad_research=SimpleNamespace()).create_smart_preview(
            CustomerPreviewRequest(product_link="https://example.com", brief=unique),
        )
    assert len(capture.requests) == 1
    findings.append(
        {
            "id": "F01_FOUNDER_BRIEF_DROPPED_WITH_URL",
            "reproduced": unique not in capture.requests[0] or source.text not in capture.requests[0],
            "expected": "Both fetched source and founder explanation reach Product Intake",
            "observed": {
                "founder_brief_present": unique in capture.requests[0],
                "source_text_present": source.text in capture.requests[0],
            },
            "model_calls": 0,
        }
    )

    store = MemoryRuntimeStateStore()
    project_id, product_id = uuid4(), uuid4()
    old = profile(product_id)
    original_icps = seed_icps(product_id)
    store.put(
        "product_intake",
        str(product_id),
        {
            "brief": old.description,
            "product": old.model_dump(mode="json"),
            "reference_links": old.reference_links,
            "questions": [],
            "answers": [],
            "answered_fields": [],
        },
    )
    store.put("icp_generation", str(product_id), original_icps.model_dump(mode="json"))
    project = {
        "id": str(project_id),
        "product_id": str(product_id),
        "customer_account_id": "audit-owner",
        "project_name": "CodeCoach",
        "project_type": "TELEGRAM_COMMUNITY",
        "reference_url": "https://t.me/CodeCoachBot",
        "customer_brief": old.description,
        "research_state": "READY",
        "research": {"marker": "old coding audience research"},
        "understanding_confirmed": True,
        "budget_usd": 20,
    }
    store.put("customer_acquisition_projects", str(project_id), project)
    service = ProductRescanService(store)
    source = ProductSourceContext(
        source_type=ProductSourceType.TELEGRAM,
        source_label="Telegram",
        link="https://t.me/CodeCoachBot",
        title="Bot",
        description="Public bot page.",
        text="",
        needs_founder_context=True,
        clarification_question="What does the bot do?",
    )
    with patch("app.customer_product_rescan.read_public_product_source", read_source):
        proposal = await service.scan(project_id, "audit-owner")
    service.confirm(
        project_id,
        "audit-owner",
        scan_id=UUID(proposal["scan_id"]),
        name="DealCoach",
        description="An AI negotiation tutor in Telegram for sales managers who practise conversations.",
        value_proposition="Sales managers rehearse negotiations in individual AI conversations.",
        known_audience="Sales managers practising commercial negotiations",
    )
    current = store.get("product_intake", str(product_id))["product"]
    # The reviewed product revision should invalidate the earlier audience.
    # Only that specific domain error is a valid outcome for this probe.
    try:
        cached = InMemoryICPService(store).get(product_id)
    except KeyError as exc:
        if exc.args != ("PRODUCT_DEPENDENCY_STALE",):
            raise
        cached = None
    after = store.get("customer_acquisition_projects", str(project_id))
    findings.extend(
        [
            {
                "id": "F02_BOT_CLASSIFIED_AS_CHANNEL",
                "reproduced": current["product_type"] == "Telegram channel",
                "expected": "Explicit AI bot identity is retained or reanalysed",
                "observed": current["product_type"],
                "input_description": current["description"],
            },
            {
                "id": "F03_ICP_NOT_INVALIDATED_AFTER_RESCAN",
                "reproduced": cached == original_icps,
                "expected": "Old coding ICPs become stale after a product/audience revision",
                "observed": {
                    "current_audience": current["known_audience"],
                    "prior_revision_rejected": cached is None,
                    "cached_icp_title": cached.icps[0].title if cached is not None else None,
                },
            },
            {
                "id": "F04_RESEARCH_READY_NOT_INVALIDATED_AFTER_RESCAN",
                "reproduced": after["research_state"] == "READY" and after["research"] == project["research"],
                "expected": "Old research is marked for refresh",
                "observed": after["research_state"],
            },
            {
                "id": "F05_PRODUCT_SEMANTIC_FIELDS_REMAIN_FROM_OLD_PRODUCT",
                "reproduced": current["use_cases"] == old.use_cases
                and current["customer_hypotheses"] == old.customer_hypotheses,
                "expected": (
                    "Use cases, audience hypotheses and positioning are recomputed or invalidated together"
                ),
                "observed": {
                    "new_description": current["description"],
                    "retained_use_cases": current["use_cases"],
                    "retained_customer_hypotheses": current["customer_hypotheses"],
                    "retained_usp": current["usp"],
                    "ui_likely_customer": CustomerFunnelService._understanding(
                        ProductProfileView.model_validate(current)
                    ).likely_customer,
                },
            },
        ]
    )
    memory = json.loads((ROOT / "docs/context/fixtures/memory_selection.json").read_text())

    class WriterRecorder:
        def __init__(self):
            self.calls = []

        async def parse(self, messages, response_model):
            self.calls.append(messages)
            return response_model(
                content_text="I like that idea.",
                context_text="A synthetic community post.",
                rationale="Wiring fixture only, not a quality assessment.",
                creative_plan={"intent": "Affinity", "attention_technique": "A warm direct reaction"},
            )

    writer = WriterRecorder()
    memory_service = SimpleNamespace(
        prompt_context_for_product=lambda *args, **kwargs: SimpleNamespace(rendered=memory["rendered"]),
    )
    play = SimpleNamespace(action_type=DistributionActionType.COMMENT, tactic_id="telegram_channel_comment")
    opportunity = SimpleNamespace(
        title="Synthetic community",
        url="https://t.me/example_fixture",
        platform=DistributionPlatform.TELEGRAM,
        metadata={"about": "A community for conversation."},
    )
    target = SelectedActionTarget(
        url="https://t.me/example_fixture/1",
        context_text="An invitation to talk.",
        source="SYNTHETIC_FIXTURE",
    )
    with (
        patch.object(get_settings(), "telegram_writer_v18_enabled", True),
        patch.object(
            get_settings(),
            "persisted_voice_writer_enabled",
            False,
        ),
    ):
        await DistributionActionComposer(provider=writer, memory_service=memory_service).compose(
            product=old,
            play=play,
            opportunity=opportunity,
            target=target,
            policy=None,
        )
    assert len(writer.calls) == 1
    received = json.loads(writer.calls[0][1].content)["project_marketing_memory"]
    findings.append(
        {
            "id": "F06_RELEVANT_MEMORY_CROPPED",
            "reproduced": memory["required_fragment"] not in received,
            "expected": "Relevant customer style feedback survives selection into the writer budget",
            "observed": {
                "available_chars": len(memory["rendered"]),
                "received_chars": len(received),
                "required_fragment_present": memory["required_fragment"] in received,
            },
        }
    )
    result = {
        "status": "BEHAVIORAL_REPRODUCTIONS_COMPLETE",
        "scope": "Synthetic fixtures in isolated memory store",
        "all_reproduced": all(f["reproduced"] for f in findings),
        "findings": findings,
        "real_llm_calls": 0,
        "external_reads": 0,
        "production_writes": 0,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
