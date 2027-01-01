"""A saved search is not a live publication queue. No services or production data."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_telegram_draft_ranking import mixed as mixed
from test_telegram_group_conversation import HANDLE, STATEMENT, _old_preview, _refresh
from test_telegram_searxng import NOW, _active, _service

from app import workspace_llm_cost_pilot as pilot
from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.config import get_settings
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_play_service import InMemoryDistributionPlayService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_message_cadence import CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE as RECEIPT
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import SEARXNG_RUN, current_plan, scheduled_scope
from app.telegram_searxng_demand import demand_for
from app.telegram_sender_formats import REVIEWED_SCOPE, reviewed_eligibility
from app.telegram_target_selection import SelectionTrace, TelegramSelectionRow


class Scenario:
    def __init__(self):
        self.store = MemoryRuntimeStateStore()
        self.product, self.project = _active(self.store, languages=())
        self.key = str(self.product.id)
        self.identity = str(uuid4())
        self.plays = []
        self.targets = {}
        self.store.put(
            "customer_telegram_automation_authorization", str(self.project), {"max_publishes_per_day": 2}
        )
        self.store.put(
            "customer_telegram_connection",
            str(self.project),
            {
                "status": "ACTIVE",
                "project_id": str(self.project),
                "telegram_user_id": 123,
                "username": "author",
            },
        )
        self.store.put(
            "distribution_identity",
            self.identity,
            {
                "id": self.identity,
                "status": "ACTIVE",
                "platform": "TELEGRAM",
                "profile_config": {"customer_project_id": str(self.project), "telegram_user_id": 123},
            },
        )

    def action(self, name, *, current=True, kind="STANDALONE_POST", post=123, sent=None, draft=True):
        play, exp, opp, act = (str(uuid4()) for _ in range(4))
        if current:
            self.plays.append(
                {
                    "id": play,
                    "product_id": self.key,
                    "icp_id": str(uuid4()),
                    "opportunity_id": opp,
                    "platform": "TELEGRAM",
                    "opportunity_kind": "CHANNEL" if kind == "COMMENT" else "GROUP",
                    "opportunity_title": name,
                    "action_type": kind,
                    "tactic_class": "COMMUNITY",
                    "tactic_id": "test",
                    "automation_level": "APPROVAL_GATED",
                    "attribution_level": "ACTION",
                    "identity_required": True,
                    "selected_identity_id": self.identity,
                    "status": "READY",
                    "hypothesis": "A useful answer can help readers.",
                    "execution_steps": ["check", "review"],
                    "success_metric": "visits",
                    "estimated_cost_min": 0,
                    "estimated_cost_max": 0,
                    "effort_hours": 1,
                    "time_to_signal_days": 1,
                    "priority_score": 10,
                }
            )
        url = f"https://t.me/{name}" + ("" if kind == "STANDALONE_POST" else f"/{post}")
        if current:
            mode = {"COMMENT": "CHANNEL_COMMENT", "REPLY": "GROUP_REPLY"}.get(kind, kind)
            self.targets[name, mode] = {
                "id": opp,
                "platform": "TELEGRAM",
                "url": f"https://t.me/{name}",
                "metadata": {"action_target_mode": mode, "action_target_url": url},
            }
        question = "Could anyone recommend a book on landscape design?"
        if kind == "REPLY" and current:
            self.targets[name, mode]["metadata"].update(
                native_research_status="VERIFIED",
                telegram_entity_id=8031,
                surface_kind="GROUP",
                recent_context=[
                    {
                        "url": url,
                        "message_id": post,
                        "text": question,
                        "published_at": (NOW - timedelta(hours=23)).isoformat(),
                    }
                ],
            )
        if not draft:
            return
        self.store.put(
            "distribution_experiment",
            exp,
            {
                "id": exp,
                "product_id": self.key,
                "action_id": act,
                "opportunity_id": opp,
                "distribution_play_id": play,
                "status": "FINISHED" if sent else "DRAFT",
                "tracking_url": "https://example.org",
                "referral_token": "never-display",
                "attribution_level": "ACTION",
            },
        )
        operational = {"distribution_play_id": play}
        if kind == "REPLY":
            operational.update(
                telegram_target_entity_id=8031,
                telegram_draft_account_id=123,
                telegram_reply_text_sha256=content_fingerprint(question),
            )
            self.store.put(
                ACTION_BASIS_NAMESPACE,
                act,
                {
                    "action_id": act,
                    "product_id": self.key,
                    "target_fingerprint": content_fingerprint(url),
                },
            )
        self.store.put(
            "distribution_action",
            act,
            {
                "id": act,
                "experiment_id": exp,
                "opportunity_id": opp,
                "platform": "TELEGRAM",
                "action_type": kind,
                "target_url": url,
                "status": "EXECUTED" if sent else "PREPARED",
                "distribution_identity_id": self.identity,
                "operational_metadata": operational,
                "content_payload": {"context_text": question} if kind == "REPLY" else {},
                "content_text": "Private text for review",
                "prepared_at": (sent or NOW).isoformat(),
                "executed_at": sent.isoformat() if sent else None,
                "automation_level": "APPROVAL_GATED",
                "attribution_level": "ACTION",
            },
        )
        return act

    def skip(self, act):
        row = self.store.get("distribution_action", act)
        self.store.put(
            "distribution_action",
            act,
            {
                **row,
                "status": "SKIPPED",
                "operational_metadata": {
                    **row["operational_metadata"],
                    "customer_skipped_target": True,
                },
            },
        )
        exp = self.store.get("distribution_experiment", row["experiment_id"])
        self.store.put("distribution_experiment", exp["id"], {**exp, "status": "CANCELLED"})

    def scan(self, *rows):
        trace = SelectionTrace()
        for i, row in enumerate(rows):
            trace.include((row.mode, str(i)), row)
            if row.reason == "ELIGIBLE" and (row.handle, row.mode) not in self.targets:
                kind = {"CHANNEL_COMMENT": "COMMENT", "GROUP_REPLY": "REPLY"}.get(row.mode, row.mode)
                self.action(row.handle, kind=kind, draft=False)
        self.store.put(
            "audience_distribution_map",
            self.key,
            {
                "product_id": self.key,
                "product_revision_id": self.store.get("product_intake", self.key)["product"]["revision_id"],
                "opportunities": list(self.targets.values()),
            },
        )
        if self.plays:
            self.store.put(
                "distribution_play_generation",
                self.key,
                {
                    "product_id": self.key,
                    "plays": self.plays,
                    "play_count": len(self.plays),
                    "product_revision_id": self.store.get("product_intake", self.key)["product"][
                        "revision_id"
                    ],
                    "ready_count": len(self.plays),
                    "blocked_count": 0,
                },
            )
        self.store.put(
            REFRESH_NAMESPACE,
            self.key,
            {
                "product_id": self.key,
                "status": "REFRESHED",
                "telegram_preflight_project_id": str(self.project),
                "attempted_at": NOW.isoformat(),
                "last_success_at": NOW.isoformat(),
                "telegram_target_selection": trace.snapshot().model_dump(mode="json"),
                "telegram_draftable_target_count": trace.eligible_count,
                "telegram_play_ids": [p["id"] for p in self.plays],
                "telegram_searxng_scope": scheduled_scope(self.store, self.product.id, self.project, NOW),
            },
        )

    def view(self):
        before = deepcopy(self.store._payloads)
        plan = CustomerTelegramDiscoveryService(self.store).for_project(self.project, now=NOW).searxng_plan
        assert self.store._payloads == before
        assert plan == current_plan(self.store, self.key, self.project, now=NOW)
        assert all(
            secret not in str(plan) for secret in (self.identity, "Private text", "never-display", "t.me/")
        )
        return plan


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_searxng_enabled", True)
    s = Scenario()
    monkeypatch.setattr(pilot, "_PRODUCT_ID", s.key)
    monkeypatch.setattr(pilot, "_PROJECT_ID", str(s.project))
    return s


def group(name, reason="PENDING"):
    return TelegramSelectionRow(handle=name, mode="STANDALONE_POST", access="READY", reason=reason)


def codes(plan):
    return {t["handle"]: t["reason"] for t in plan["stock"]["targets"]}


def test_skip_and_new_drafts_change_stock_without_another_search(scenario):
    s = scenario
    s.action("ready_chat")
    s.action("cooling_chat", current=False, sent=NOW - timedelta(hours=12))
    s.action("cooling_chat")
    s.action("old_chat", current=False)
    reply = s.action("reply_chat", kind="REPLY")
    first = [group("ready_chat"), group("cooling_chat"), group("old_chat")]
    s.scan(
        *first,
        TelegramSelectionRow(handle="reply_chat", mode="GROUP_REPLY", access="READY", reason="PENDING"),
    )
    before = s.view()
    assert before["groups"] == 2
    assert before["verification"] == "ENOUGH_TARGETS"
    s.skip(reply)
    plan = s.view()
    assert plan["groups"] == 1 and plan["channels"] == 0
    assert plan["verification"] == "RESERVE_EMPTY" and plan["formats"] == ["CHANNEL"]
    assert codes(plan) == {
        "ready_chat": "READY",
        "old_chat": "OLD_PLAN",
        "cooling_chat": "COOLDOWN",
        "reply_chat": "SKIPPED",
    }
    # A new post in the same conversation is not the skipped one.
    s.action("reply_chat", kind="REPLY", post=144)
    s.action("open_channel", kind="COMMENT")
    s.scan(
        *first,
        TelegramSelectionRow(handle="reply_chat", mode="GROUP_REPLY", access="READY", reason="ELIGIBLE"),
        TelegramSelectionRow(
            handle="open_channel", mode="CHANNEL_COMMENT", access="READY", reason="ELIGIBLE"
        ),
    )
    plan = s.view()
    assert plan["groups"] == 2 and plan["channels"] == 1
    assert plan["stock"]["ready"] == 3 and plan["stock"]["available"] == 0
    assert plan["stock"]["excluded"] == 2
    assert plan["collection"] == plan["verification"] == "ENOUGH_TARGETS"


def channel(name, reason="ELIGIBLE"):
    return TelegramSelectionRow(handle=name, mode="CHANNEL_COMMENT", access="READY", reason=reason)


def receipt(s, action, *, minutes=20, outcome="EXECUTED", **details):
    at = (NOW - timedelta(minutes=minutes)).isoformat()
    s.store.put(
        RECEIPT,
        action,
        {
            "action_id": action,
            "outcome": outcome,
            "published_at": at if outcome == "EXECUTED" else None,
            "created_at": at,
            "metadata": {"telegram_user_id": 123, **details},
            "message": "test",
        },
    )


def test_discovery_keeps_the_saved_group_post_when_no_new_topic_is_found(mixed, monkeypatch):
    m = mixed
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    key, text = _old_preview(m, previous=STATEMENT)
    sender = m.identity.model_copy(
        update={
            "profile_config": {**m.identity.profile_config, "rollout_scope": REVIEWED_SCOPE},
            "eligibility": reviewed_eligibility(),
        }
    )
    distribution_control_plane_service._persist_identity(sender)
    row, _ = _refresh(m, monkeypatch, STATEMENT, from_cache=True)
    assert row["reason"] == "PENDING" and row["draft_reason"] == "NO_FRESH_CONTEXT"
    demand = demand_for(
        m.store,
        product_id=m.product.id,
        project_id=m.project,
        allowed=("CHANNEL", "GROUP"),
        now=datetime.now(UTC),
    )
    assert demand.groups == 1 and demand.needed == 0 and demand.gaps == ("CHANNEL",)
    assert demand.stock.public()["targets"] == [{"handle": HANDLE, "surface": "GROUP", "reason": "READY"}]
    assert m.store.get("distribution_action", key)["content_text"] == text


def test_no_replacement_context_does_not_remove_a_deliverable_post_from_the_plan(scenario):
    s = scenario
    post = s.action("saved_chat")
    s.action("saved_channel", kind="COMMENT")
    row = group("saved_chat")
    row.draft_reason = "NO_FRESH_CONTEXT"
    s.scan(row, channel("saved_channel", "PENDING"))
    plan = s.view()
    assert codes(plan) == {"saved_chat": "READY", "saved_channel": "READY"}
    assert plan["stock"]["ready"] == 2 and plan["stock"]["available"] == 0
    assert plan["collection"] == plan["verification"] == "ENOUGH_TARGETS"

    s.skip(post)
    plan = s.view()
    assert codes(plan)["saved_chat"] == "SKIPPED"
    assert plan["groups"] == plan["stock"]["available"] == 0
    assert plan["formats"] == ["GROUP"]


def test_no_replacement_context_keeps_delivery_and_format_checks(scenario):
    s = scenario
    s.action("quiet_chat", current=False, sent=NOW - timedelta(hours=96))
    s.action("quiet_chat")
    s.action("old_chat", current=False)
    s.action("cooling_chat", current=False, sent=NOW - timedelta(hours=12))
    s.action("cooling_chat")
    s.action("question_chat", kind="REPLY")
    s.action("changed_chat", kind="REPLY")
    rows = [
        group("quiet_chat"),
        group("old_chat"),
        group("cooling_chat"),
        TelegramSelectionRow(handle="question_chat", mode="GROUP_REPLY", access="READY", reason="PENDING"),
        group("changed_chat"),
        group("preview_chat", "GROUP_DRAFT_PENDING"),
    ]
    for row in rows:
        row.draft_reason = "NO_FRESH_CONTEXT"
    s.scan(*rows)
    plan = s.view()
    assert codes(plan) == {
        "quiet_chat": "NO_CONTEXT",
        "old_chat": "OLD_PLAN",
        "cooling_chat": "COOLDOWN",
        "question_chat": "NO_CONTEXT",
        "changed_chat": "NO_CONTEXT",
        "preview_chat": "NO_CONTEXT",
    }
    assert plan["groups"] == plan["stock"]["available"] == 0


def test_group_reservation_counts_only_the_saved_post_and_preserves_an_uncertain_reply(scenario):
    s = scenario
    s.action("mixed_chat")
    reply = s.action("mixed_chat", kind="REPLY")
    row = group("mixed_chat")
    row.draft_reason = "NO_FRESH_CONTEXT"
    s.scan(row)
    plan = s.view()
    assert plan["groups"] == plan["stock"]["ready"] == 1
    receipt(s, reply, outcome="IN_PROGRESS")
    plan = s.view()
    assert codes(plan) == {"mixed_chat": "UNKNOWN"}
    assert plan["collection"] == plan["verification"] == "UNAVAILABLE"


@pytest.mark.parametrize("draft_reason", [None, "NO_FRESH_CONTEXT"])
async def test_unknown_result_cannot_create_demand_or_call_the_search_provider(scenario, draft_reason):
    s = scenario
    action = s.action("pending_chat")
    row = group("pending_chat")
    row.draft_reason = draft_reason
    s.scan(row)
    receipt(s, action, outcome="IN_PROGRESS")
    plan = s.view()
    assert plan["collection"] == plan["verification"] == "UNAVAILABLE"
    assert codes(plan) == {"pending_chat": "UNKNOWN"}
    worker, search = _service(s.store, return_value=())
    assert await worker.run_once(now=NOW) is None
    search.assert_not_awaited()
    receipt(s, action, minutes=100)
    assert codes(s.view()) == {"pending_chat": "HANDLED"}


def test_account_pause_applies_to_free_targets_and_prepared_comments(scenario):
    s = scenario
    s.action("other_channel", kind="COMMENT")
    s.scan(group("ready_group", "ELIGIBLE"), channel("new_channel"), channel("other_channel"))
    action = str(uuid4())
    receipt(s, action, action_type="COMMENT", target_username="first_channel")
    plan = s.view()
    assert set(codes(plan).values()) == {"COOLDOWN"}
    assert plan["channels"] == plan["groups"] == 0
    receipt(s, action, minutes=90, action_type="COMMENT", target_username="new_channel")
    assert codes(s.view()) == {
        "other_channel": "READY",
        "ready_group": "AVAILABLE",
        "new_channel": "COOLDOWN",
    }


def test_available_group_recovers_after_pilot_pause_only_with_fresh_conversation(scenario):
    s = scenario
    s.action("fresh_chat", current=False, sent=NOW - timedelta(hours=96))
    s.scan(group("fresh_chat", "ELIGIBLE"))
    assert codes(s.view()) == {"fresh_chat": "NO_CONTEXT"}
    url = "https://t.me/fresh_chat"
    meta = {
        "handle": "fresh_chat",
        "telegram_entity_id": 1801,
        "surface_kind": "GROUP",
        "native_research_status": "VERIFIED",
        "community_fit_pass": True,
        "audience_decision": "CONFIRMED",
        "group_evidence_version": 1,
        "member_count": 23,
        "source_checked_at": NOW.isoformat(),
        "action_target_mode": "STANDALONE_POST",
        "action_target_url": url,
        "recent_context": [
            {
                "message_id": 58,
                "text": "The next meetup is in our new venue",
                "url": f"{url}/58",
                "published_at": (NOW - timedelta(minutes=10)).isoformat(),
            }
        ],
        "product_revision_id": s.store.get("product_intake", s.key)["product"]["revision_id"],
    }
    TelegramCommunityRegistry(s.store).upsert(
        product_id=s.product.id,
        canonical_key="telegram:1801:community",
        title="Meetings",
        url=url,
        kind="GROUP",
        metadata=meta,
    )
    mapping = s.store.get("audience_distribution_map", s.key)
    mapping["opportunities"][0]["metadata"] = meta
    s.store.put("audience_distribution_map", s.key, mapping)
    assert codes(s.view()) == {"fresh_chat": "AVAILABLE"}


async def test_real_worker_transfers_only_the_shortfall_after_a_skip(scenario):
    s = scenario
    s.action("first_chat")
    second = s.action("second_chat")
    s.scan(group("first_chat"), group("second_chat"))
    worker, search = _service(s.store, return_value=("new_address", "spare_address"))
    assert (await worker.run_once(now=NOW))["reserved_count"] == 2
    assert s.view()["verification"] == "ENOUGH_TARGETS"
    s.skip(second)
    assert s.view()["verification"] == "QUEUED"
    for minutes in (5, 10):
        await worker.run_once(now=NOW + timedelta(minutes=minutes))
    state = s.store.get(SEARXNG_RUN, s.key)
    assert state["reserve_size"] == 1 and state["last_release"]["staged_count"] == 1
    rows = TelegramCommunityRegistry(s.store).list_for_product(s.key)
    assert len(rows) == 1 and rows[0]["metadata"]["actionability"] == "RESEARCH_ONLY"
    search.assert_awaited_once()


def test_distinct_availability_prices_and_scope(scenario):
    s = scenario
    s.scan(
        group("one_chat", "ELIGIBLE"),
        TelegramSelectionRow(handle="one_chat", mode="GROUP_REPLY", access="READY", reason="ELIGIBLE"),
        TelegramSelectionRow(
            handle="paid_chat",
            mode="STANDALONE_POST",
            access="PRECHECK_FAILED",
            reason="PRECHECK_FAILED",
            access_failure="PAID_MESSAGE_REQUIRED",
            required_stars=7,
        ),
        group("done_chat", "PROCESSED"),
    )
    plan = s.view()
    assert plan["groups"] == 1 and plan["stock"]["available"] == 1
    assert codes(plan) == {"one_chat": "AVAILABLE", "paid_chat": "PAID", "done_chat": "HANDLED"}
    other = str(uuid4())
    s.store.put("customer_acquisition_projects", other, {"id": other, "product_id": s.key})
    assert CustomerTelegramDiscoveryService(s.store).for_project(s.project, now=NOW).searxng_plan is None


def test_sender_and_active_plan_are_rechecked_after_a_scan(scenario):
    s = scenario
    action = s.action("reader_chat")
    s.scan(group("reader_chat", "ELIGIBLE"))
    assert codes(s.view()) == {"reader_chat": "READY"}
    row = s.store.get("distribution_identity", s.identity)
    s.store.put("distribution_identity", s.identity, {**row, "status": "PAUSED"})
    assert codes(s.view()) == {"reader_chat": "BLOCKED"}
    s.store.put("distribution_identity", s.identity, row)
    s.store.delete("distribution_play_generation", s.key)
    assert codes(s.view()) == {"reader_chat": "OLD_PLAN"}
    assert s.store.get("distribution_action", action)["status"] == "PREPARED"


def test_preview_without_sender_and_removed_free_target(scenario):
    s = scenario
    s.scan(
        group("available_chat", "ELIGIBLE"),
        TelegramSelectionRow(
            handle="preview_chat",
            mode="STANDALONE_POST",
            access="READY",
            reason="GROUP_DRAFT_AVAILABLE",
            draft_reason="NEW",
        ),
    )
    assert codes(s.view()) == {"available_chat": "AVAILABLE", "preview_chat": "BLOCKED"}
    s.store.delete("distribution_play_generation", s.key)
    assert codes(s.view())["available_chat"] == "OLD_PLAN"


@pytest.mark.parametrize(("post", "expected"), [(102, "COOLDOWN"), (103, "AVAILABLE")])
def test_channel_post_gap_survives_renaming(scenario, post, expected):
    s = scenario
    s.action("renamed_channel", kind="COMMENT", post=post, draft=False)
    s.targets["renamed_channel", "CHANNEL_COMMENT"]["metadata"]["telegram_entity_id"] = 789
    s.scan(channel("renamed_channel"))
    receipt(
        s,
        str(uuid4()),
        minutes=25 * 60,
        action_type="COMMENT",
        target_username="former_channel",
        source_community_id=789,
        comment_to_message_id=100,
    )
    assert codes(s.view())["renamed_channel"] == expected


def test_real_selection_reservation_does_not_mask_a_skip_or_later_price(scenario):
    s = scenario
    act = s.action("reserved_chat")
    s.scan()
    (play,) = InMemoryDistributionPlayService(s.store).get(s.product.id).plays
    identity = SimpleNamespace(
        id=UUID(s.identity),
        profile_config={
            "customer_project_id": str(s.project),
            "telegram_user_id": 123,
        },
    )
    row = group("reserved_chat", "NOT_IN_PLAN")
    target = (row.mode, "https://t.me/reserved_chat")
    AutonomousOpportunityRefreshService(store=s.store)._record_plan_decisions(
        s.product.id,
        SimpleNamespace(allowed_actions=[play.action_type]),
        [play],
        {play.opportunity_id: (target, {target}, row, None)},
        {"identities": [identity]},
    )
    assert row.reason == "PENDING"
    s.scan(row)
    assert codes(s.view()) == {"reserved_chat": "READY"}
    original = s.store.get(REFRESH_NAMESPACE, s.key)
    s.skip(act)
    assert codes(s.view()) == {"reserved_chat": "SKIPPED"}
    memory = TelegramCommunityRestrictionMemory(s.store)
    account_key = memory.account_key(s.project)
    s.store.put(
        "telegram_publisher_access",
        memory._key(s.project, row.handle),
        {
            "project_id": str(s.project),
            "community_handle": row.handle,
            "publisher_account_key": account_key,
            "status": "PRECHECK_FAILED",
            "reason": "PAID_MESSAGE_REQUIRED",
            "checked_at": NOW.isoformat(),
        },
    )
    assert codes(s.view()) == {"reserved_chat": "PAID"}
    assert s.store.get(REFRESH_NAMESPACE, s.key) == original


def test_updated_unrelated_post_and_profile_requirement(scenario):
    s = scenario
    act = s.action("book_channel", kind="COMMENT", post=321)
    s.scan(channel("book_channel"))
    assert codes(s.view())["book_channel"] == "READY"
    s.store.put(
        "telegram_profile_conversion_pack",
        "example",
        {
            "project_id": str(s.project),
            "action_id": act,
            "status": "DRAFT",
        },
    )
    assert codes(s.view())["book_channel"] == "BLOCKED"
    s.store.delete("telegram_profile_conversion_pack", "example")
    mapping = s.store.get("audience_distribution_map", s.key)
    mapping["opportunities"][0]["metadata"]["action_target_url"] = "https://t.me/book_channel/322"
    s.store.put("audience_distribution_map", s.key, mapping)
    assert codes(s.view())["book_channel"] == "NO_CONTEXT"


@pytest.mark.parametrize("outcome", ["IN_PROGRESS", "FAILED"])
async def test_uncertain_channel_receipt_takes_precedence_over_cadence(scenario, outcome):
    s = scenario
    action = s.action("book_channel", kind="COMMENT")
    s.scan(channel("book_channel"))
    receipt(
        s,
        action,
        outcome=outcome,
        action_type="COMMENT",
        target_username="book_channel",
        reply_to_message_id=123,
        **({"error_code": "PUBLISH_FAILED"} if outcome == "FAILED" else {}),
    )
    plan = s.view()
    assert codes(plan) == {"book_channel": "UNKNOWN"}
    assert plan["collection"] == plan["verification"] == "UNAVAILABLE"
    worker, search = _service(s.store, return_value=("other_channel",))
    assert await worker.run_once(now=NOW) is None
    search.assert_not_awaited()


@pytest.mark.parametrize("draft", [True, False])
def test_reply_expires_at_24_hours_while_selection_is_fresh(scenario, draft):
    s = scenario
    s.action("garden_chat", kind="REPLY", draft=draft)
    s.scan(
        TelegramSelectionRow(
            handle="garden_chat",
            mode="GROUP_REPLY",
            access="READY",
            reason="PENDING" if draft else "ELIGIBLE",
        )
    )
    assert codes(s.view()) == {"garden_chat": "READY" if draft else "AVAILABLE"}
    at_limit = current_plan(s.store, s.key, s.project, now=NOW + timedelta(hours=1))
    assert codes(at_limit) == {"garden_chat": "NO_CONTEXT"}
    assert at_limit["groups"] == 0


@pytest.mark.parametrize("lost", ["text", "sender", "basis", "peer", "edited"])
def test_reply_requires_the_original_question_and_binding(scenario, lost):
    s = scenario
    act = s.action("garden_chat", kind="REPLY")
    row = s.store.get("distribution_action", act)
    if lost == "text":
        row["content_payload"].clear()
    elif lost == "sender":
        row["operational_metadata"].pop("telegram_draft_account_id")
    elif lost == "basis":
        s.store.delete(ACTION_BASIS_NAMESPACE, act)
    elif lost == "peer":
        row["operational_metadata"]["telegram_target_entity_id"] = 9999
    else:
        s.targets["garden_chat", "GROUP_REPLY"]["metadata"]["recent_context"][0]["text"] = "Changed question?"
    s.store.put("distribution_action", act, row)
    s.scan(TelegramSelectionRow(handle="garden_chat", mode="GROUP_REPLY", access="READY", reason="PENDING"))
    plan = s.view()
    assert codes(plan) == {"garden_chat": "NO_CONTEXT"}
    assert not plan["groups"] and not plan["stock"]["ready"]


def test_history_read_cost_and_cache_do_not_grow_per_action_or_survive_a_skip(scenario, monkeypatch):
    s = scenario
    act = s.action("garden_chat")
    s.scan(group("garden_chat"))
    reads = []
    original = s.store.get

    def counted(namespace, key):
        reads.append(namespace)
        return original(namespace, key)

    monkeypatch.setattr(s.store, "get", counted)
    before = current_plan(s.store, s.key, s.project, now=NOW)
    baseline = len(reads)
    for i in range(300):
        s.action(f"older_{i}", current=False, sent=NOW - timedelta(days=40 + i))
    reads.clear()
    assert current_plan(s.store, s.key, s.project, now=NOW) == before
    assert len(reads) <= baseline + 1
    assert "distribution_action" not in reads and RECEIPT not in reads
    s.skip(act)
    assert codes(s.view()) == {"garden_chat": "SKIPPED"}
