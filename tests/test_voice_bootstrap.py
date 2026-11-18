"""Existing-product initial voice bootstrap: no-pay default and exact-job paid gate."""
import argparse
from uuid import uuid4

import pytest

from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore
from app.voice_bootstrap import APPROVAL, VoiceInitialBootstrap, run
from app.voice_initial_worker import VOICE_BUDGET_SLOT_NAMESPACE
from app.voice_profiles import VoiceProfileService


class DurableFakeStore(MemoryRuntimeStateStore):
    """In-memory for tests, but emulates a durable backend capability."""
    ephemeral = False


class VoiceLLM:
    def __init__(self):
        self.calls = 0

    async def parse(self, messages, response_model):
        self.calls += 1
        return response_model(
            character_summary=(
                "An observant and gently witty character with specific reactions "
                "rather than generic advice."
            ),
            default_tone="Conversational, perceptive, calm, and lightly playful.",
            speech_traits=[
                "Responds to a concrete detail rather than summarizing the post.",
                "Varies rhythm without forcing jokes or questions.",
            ],
            adaptation_rules=[
                "Be matter-of-fact in a serious discussion.",
                "Let mild wit show in informal conversations.",
            ],
            style_instruction=(
                "Write with quiet confidence and perceptive, low-key humour. "
                "Notice the specific tension or choice in the selected post, "
                "and say one grounded thing about it. Avoid invented biography "
                "and product marketing. Be conversational rather than formal."
            ),
            derivation_summary=(
                "The product is an interactive AI character for conversational engagement."
            ),
            fact_refs=["product.description"],
            examples=[
                {
                    "surface": "CHANNEL_COMMENT",
                    "context": "An event explains a new dress code",
                    "message": "Похоже, дресс-код уже стал половиной программы.",
                },
                {
                    "surface": "GROUP_REPLY",
                    "context": "Someone wonders about timing",
                    "message": "Вот где расписание становится интереснее афиши.",
                },
            ],
        )


def fixture_data(*, confirmed=True, durable=True):
    store = DurableFakeStore() if durable else MemoryRuntimeStateStore()
    project_id, product_id = uuid4(), uuid4()
    product = {
        "id": str(product_id), "status": "CONFIRMED",
        "name": "Example Character",
        "description": "An interactive AI character for conversation with adults.",
        "value_proposition": "Interesting character-led conversations",
        "known_audience": ["People who enjoy playful dialogue"],
    }
    store.put("customer_acquisition_projects", str(project_id), {
        "id": str(project_id), "product_id": str(product_id),
        "understanding_confirmed": confirmed,
    })
    store.put("product_intake", str(product_id), {"product": product})
    return store, project_id, product_id, product


def args(project_id, product_id, *, reserve_only=False, generate_paid=False,
         expected_job_id="", ack="", monthly_budget_usd="0.50",
         reservation_usd="0.25", max_output_tokens=1600):
    return argparse.Namespace(
        project_id=project_id, product_id=product_id,
        reserve_only=reserve_only, generate_paid=generate_paid,
        expected_job_id=expected_job_id, ack=ack,
        monthly_budget_usd=monthly_budget_usd, reservation_usd=reservation_usd,
        max_output_tokens=max_output_tokens,
    )


def settings():
    return Settings(
        _env_file=None, runtime_storage="database",
        llm_provider="openai", openai_api_key="test-key",
    )


@pytest.mark.asyncio
async def test_preflight_has_no_store_mutation_or_provider_call():
    store, pid, product_id, _ = fixture_data()
    before = len(store.list_namespace("voice_profile_generation_jobs"))
    result = await run(args(pid, product_id), store=store, settings=settings())
    assert result["status"] == "RESERVATION_NEEDED"
    assert result["provider_calls"] == 0
    assert len(store.list_namespace("voice_profile_generation_jobs")) == before
    assert store.list_namespace(VOICE_BUDGET_SLOT_NAMESPACE) == []


@pytest.mark.asyncio
async def test_existing_confirmed_product_can_be_reserved_then_generated_exactly_once():
    store, pid, product_id, product = fixture_data()
    cli_settings = settings()
    reserve_args = args(pid, product_id, reserve_only=True)
    first = await run(reserve_args, store=store, settings=cli_settings)
    second = await run(reserve_args, store=store, settings=cli_settings)
    assert first == second
    assert first["status"] == "RESERVED"
    assert len(store.list_namespace("voice_profile_generation_jobs")) == 1
    provider = VoiceLLM()
    paid = args(
        pid, product_id, generate_paid=True, expected_job_id=first["job_id"],
        ack=APPROVAL,
    )
    completed = await run(paid, store=store, settings=cli_settings, provider=provider)
    assert completed["status"] == "VOICE_INITIAL_CREATED"
    assert completed["provider_calls"] == 1
    assert provider.calls == 1
    assert len(store.list_namespace(VOICE_BUDGET_SLOT_NAMESPACE)) == 1
    active = VoiceProfileService(store).active(
        project_id=pid, product_id=product_id, product_data=product,
    )
    assert str(active.id) == completed["voice_profile_version_id"]
    assert VoiceInitialBootstrap(store).plan(
        project_id=pid, product_id=product_id
    )["status"] == "ACTIVE"
    with pytest.raises(RuntimeError, match="EXPECTED_RESERVED_JOB"):
        await run(paid, store=store, settings=cli_settings, provider=provider)
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_mismatched_or_missing_job_never_charges_or_processes_other_projects():
    store, pid, product_id, _ = fixture_data()
    other_pid, other_product_id = uuid4(), uuid4()
    original = store.get("product_intake", str(product_id))["product"]
    store.put("customer_acquisition_projects", str(other_pid), {
        "id": str(other_pid), "product_id": str(other_product_id),
        "understanding_confirmed": True,
    })
    store.put("product_intake", str(other_product_id), {
        "product": {**original, "id": str(other_product_id)},
    })
    primary = VoiceInitialBootstrap(store).reserve(project_id=pid, product_id=product_id)
    other = VoiceInitialBootstrap(store).reserve(
        project_id=other_pid, product_id=other_product_id
    )
    provider = VoiceLLM()
    with pytest.raises(RuntimeError, match="EXPECTED_RESERVED_JOB"):
        await run(args(
            pid, product_id, generate_paid=True, ack=APPROVAL,
            expected_job_id=other["job_id"],
        ), store=store, settings=settings(), provider=provider)
    assert provider.calls == 0
    completed = await run(args(
        pid, product_id, generate_paid=True, ack=APPROVAL,
        expected_job_id=primary["job_id"],
    ), store=store, settings=settings(), provider=provider)
    assert completed["status"] == "VOICE_INITIAL_CREATED"
    assert provider.calls == 1
    assert VoiceInitialBootstrap(store).plan(
        project_id=other_pid, product_id=other_product_id
    )["status"] == "RESERVED"


@pytest.mark.asyncio
async def test_paid_cli_requires_durable_store_explicit_ack_and_budget():
    store, pid, product_id, _ = fixture_data(durable=False)
    provider = VoiceLLM()
    with pytest.raises(RuntimeError, match="DURABLE_DATABASE"):
        await run(args(pid, product_id, reserve_only=True),
                  store=store, settings=settings())
    with pytest.raises(RuntimeError, match="DURABLE_DATABASE"):
        await run(args(pid, product_id, generate_paid=True, ack=APPROVAL),
                  store=store, settings=settings(), provider=provider)
    durable, pid, product_id, _ = fixture_data()
    job = VoiceInitialBootstrap(durable).reserve(project_id=pid, product_id=product_id)
    for candidate in (
        args(pid, product_id, generate_paid=True, expected_job_id=job["job_id"]),
        args(pid, product_id, generate_paid=True, expected_job_id=job["job_id"],
             ack=APPROVAL, reservation_usd="1.0"),
        args(pid, product_id, generate_paid=True, expected_job_id=job["job_id"],
             ack=APPROVAL, max_output_tokens=5000),
    ):
        with pytest.raises((PermissionError, ValueError)):
            await run(candidate, store=durable, settings=settings(), provider=provider)
    assert provider.calls == 0
    assert durable.list_namespace(VOICE_BUDGET_SLOT_NAMESPACE) == []


@pytest.mark.asyncio
async def test_bootstrap_refuses_unconfirmed_or_changed_product():
    store, pid, product_id, _ = fixture_data(confirmed=False)
    bootstrap = VoiceInitialBootstrap(store)
    with pytest.raises(PermissionError, match="EXPLICITLY_UNCONFIRMED"):
        bootstrap.plan(project_id=pid, product_id=product_id)
    store, pid, product_id, _ = fixture_data()
    job = VoiceInitialBootstrap(store).reserve(project_id=pid, product_id=product_id)
    row = store.get("product_intake", str(product_id))
    row["product"]["description"] = "A totally different service no longer aligned with voice."
    store.put("product_intake", str(product_id), row)
    with pytest.raises(RuntimeError, match="EXPECTED_RESERVED_JOB"):
        await run(args(
            pid, product_id, generate_paid=True,
            expected_job_id=job["job_id"], ack=APPROVAL,
        ), store=store, settings=settings(), provider=VoiceLLM())


@pytest.mark.asyncio
async def test_inspect_active_returns_real_saved_character_without_new_model_call():
    store, pid, product_id, _ = fixture_data()
    job = VoiceInitialBootstrap(store).reserve(project_id=pid, product_id=product_id)
    provider = VoiceLLM()
    await run(args(
        pid, product_id, generate_paid=True, ack=APPROVAL,
        expected_job_id=job["job_id"],
    ), store=store, settings=settings(), provider=provider)
    snapshot = VoiceInitialBootstrap(store).inspect(project_id=pid, product_id=product_id)
    assert snapshot["status"] == "ACTIVE_VOICE_INSPECTED"
    assert "perceptive" in snapshot["character"]["style_instruction"].lower()
    assert snapshot["character"]["examples"][0]["origin"] == "SYNTHETIC_UNVERIFIED"
    assert snapshot["provider_calls"] == 0
    assert snapshot["publication_actions"] == 0
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_legacy_confirmed_project_preflight_is_readonly_and_explicit_reserve_backfills():
    store, pid, product_id, product = fixture_data()
    before = store.get("customer_acquisition_projects", str(pid))
    before.pop("understanding_confirmed")
    store.put("customer_acquisition_projects", str(pid), before)
    provider = VoiceLLM()

    planned = await run(args(pid, product_id), store=store, settings=settings())
    assert planned["status"] == "LEGACY_CONFIRMATION_BACKFILL_REQUIRED"
    assert planned["provider_calls"] == 0
    assert "understanding_confirmed" not in store.get(
        "customer_acquisition_projects", str(pid)
    )
    assert not store.list_namespace("voice_profile_generation_jobs")

    reserved = await run(
        args(pid, product_id, reserve_only=True), store=store,
        settings=settings(), provider=provider,
    )
    assert reserved["status"] == "RESERVED"
    assert reserved["provider_calls"] == 0
    project = store.get("customer_acquisition_projects", str(pid))
    assert project["understanding_confirmed"] is True
    assert project["voice_legacy_confirmation_source"] == "CONFIRMED_PRODUCT_PROFILE"
    assert store.list_namespace(VOICE_BUDGET_SLOT_NAMESPACE) == []
    assert provider.calls == 0
    complete = await run(args(
        pid, product_id, generate_paid=True,
        expected_job_id=reserved["job_id"], ack=APPROVAL,
    ), store=store, settings=settings(), provider=provider)
    assert complete["status"] == "VOICE_INITIAL_CREATED"
    assert provider.calls == 1
    assert VoiceProfileService(store).active(
        project_id=pid, product_id=product_id, product_data=product
    ).id


@pytest.mark.asyncio
async def test_explicitly_unconfirmed_legacy_project_cannot_be_backfilled_or_charged():
    store, pid, product_id, _ = fixture_data(confirmed=False)
    before = store.get("customer_acquisition_projects", str(pid))
    with pytest.raises(PermissionError, match="EXPLICITLY_UNCONFIRMED"):
        await run(args(pid, product_id), store=store, settings=settings())
    with pytest.raises(PermissionError, match="EXPLICITLY_UNCONFIRMED"):
        await run(
            args(pid, product_id, reserve_only=True),
            store=store, settings=settings(), provider=VoiceLLM(),
        )
    assert store.get("customer_acquisition_projects", str(pid)) == before
    assert store.list_namespace(VOICE_BUDGET_SLOT_NAMESPACE) == []


@pytest.mark.asyncio
async def test_absent_flag_is_not_confirmation_without_confirmed_product():
    store, pid, product_id, _ = fixture_data()
    project = store.get("customer_acquisition_projects", str(pid))
    project.pop("understanding_confirmed")
    store.put("customer_acquisition_projects", str(pid), project)
    record = store.get("product_intake", str(product_id))
    record["product"]["status"] = "DRAFT"
    store.put("product_intake", str(product_id), record)
    with pytest.raises(PermissionError, match="PROFILE_NOT_CONFIRMED"):
        await run(args(pid, product_id), store=store, settings=settings())
    with pytest.raises(PermissionError, match="PROFILE_NOT_CONFIRMED"):
        await run(
            args(pid, product_id, reserve_only=True),
            store=store, settings=settings(),
        )
    assert "understanding_confirmed" not in store.get(
        "customer_acquisition_projects", str(pid)
    )


@pytest.mark.asyncio
async def test_readonly_plan_exposes_safe_failed_schema_fields_without_paid_retry():
    store, pid, product_id, _ = fixture_data()
    reserved = VoiceInitialBootstrap(store).reserve(
        project_id=pid, product_id=product_id
    )

    class InvalidProvider:
        calls = 0

        async def parse(self, messages, response_model):
            self.calls += 1
            return response_model(
                character_summary="invalid",
                default_tone="invalid",
                speech_traits=[], adaptation_rules=[],
                style_instruction="invalid",
                derivation_summary="invalid",
                fact_refs=[], examples=[],
            )

    provider = InvalidProvider()
    run_result = await run(args(
        pid, product_id, generate_paid=True, ack=APPROVAL,
        expected_job_id=reserved["job_id"],
    ), store=store, settings=settings(), provider=provider)
    assert run_result["status"] == "VOICE_PROVIDER_OUTCOME_UNKNOWN"
    assert provider.calls == 1

    current = await run(args(pid, product_id), store=store, settings=settings())
    assert current["status"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert current["error_code"] == "MODEL_SCHEMA_VALIDATION_FAILED"
    assert current["validation_diagnostics"]
    assert {"field", "type"} == set(current["validation_diagnostics"][0])
    assert all(
        "invalid" not in value
        for error in current["validation_diagnostics"] for value in error.values()
    )
    assert (await run(
        args(pid, product_id), store=store, settings=settings()
    )) == current
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_failed_old_prompt_job_remains_in_history_but_cannot_block_v2_reserve():
    store, pid, product_id, _ = fixture_data()
    seed = VoiceInitialBootstrap(store).reserve(
        project_id=pid, product_id=product_id
    )
    current = store.get("voice_profile_generation_jobs", seed["job_id"])
    store.clear_namespace("voice_profile_generation_jobs")
    old = {
        **current, "id": "historical-failed-voice-v1",
        "generator_prompt_version": "voice_generator_prompt_v1",
        "status": "PROVIDER_OUTCOME_UNKNOWN", "error_code": "GENERATION_FAILED",
    }
    store.put("voice_profile_generation_jobs", old["id"], old)
    before = store.get("voice_profile_generation_jobs", old["id"])

    plan = VoiceInitialBootstrap(store).plan(project_id=pid, product_id=product_id)
    assert plan["status"] == "RESERVATION_NEEDED"
    assert plan["provider_calls"] == 0
    assert store.get("voice_profile_generation_jobs", old["id"]) == before

    new = VoiceInitialBootstrap(store).reserve(
        project_id=pid, product_id=product_id
    )
    assert new["status"] == "RESERVED"
    assert new["job_id"] == seed["job_id"]
    assert new["job_id"] != old["id"]
    assert store.get("voice_profile_generation_jobs", old["id"]) == before
    assert len(store.list_namespace("voice_profile_generation_jobs")) == 2
    provider = VoiceLLM()
    paid = await run(args(
        pid, product_id, generate_paid=True, ack=APPROVAL,
        expected_job_id=new["job_id"], monthly_budget_usd="0.50",
        reservation_usd="0.25",
    ), store=store, settings=settings(), provider=provider)
    assert paid["status"] == "VOICE_INITIAL_CREATED"
    assert provider.calls == 1
    assert store.get("voice_profile_generation_jobs", old["id"]) == before


@pytest.mark.asyncio
async def test_bootstrap_and_worker_share_audience_source_and_allow_refresh():
    from app.product_revisions import product_revision

    store, project_id, product_id, product = fixture_data()
    audience = {
        "portrait_version": "audience_portrait_v2",
        "product_revision_id": product_revision(product),
        "icps": [{"title": "Dialogue enthusiasts", "description": "People who enjoy dialogue",
                  "audience_terms": ["dialogue"]}],
    }
    store.put("icp_generation", str(product_id), audience)
    bootstrap = VoiceInitialBootstrap(store)
    plan = bootstrap.reserve(project_id=project_id, product_id=product_id)
    profiles = VoiceProfileService(store)
    assert plan["source_fingerprint"] == profiles.job(plan["job_id"]).source_fingerprint
    first = await profiles.generate_reserved(
        plan["job_id"], provider=VoiceLLM(), allow_llm_call=True, activate_initial=True,
    )
    audience["icps"][0]["title"] = "Comedy enthusiasts"
    store.put("icp_generation", str(product_id), audience)
    refresh = bootstrap.reserve(project_id=project_id, product_id=product_id)
    assert refresh["refresh_required"] is True
    assert refresh["status"] == "RESERVED"
    assert profiles.job(refresh["job_id"]).parent_version_id == first.id
    assert bootstrap.plan(project_id=project_id, product_id=product_id)["job_id"] == refresh["job_id"]
