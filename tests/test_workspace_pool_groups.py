"""Two real planning paths on offline Telegram groups. No live service or payment."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from telethon import types
from test_autonomous_telegram_pending_scope import seed_plan
from test_telegram_writer_v18 import Recorder
from test_workspace_pool_allocation import ready as ready
from test_workspace_pool_targets import ReadOnlyClient
from test_workspace_telegram_pool_routes import env as route_env  # noqa: F401

from app import autonomous_growth as growth
from app import workspace_pool_allocation as pool
from app import workspace_pool_drafts as drafts
from app import workspace_pool_targets as targets
from app.account_pool_store import SESSION_NAMESPACE
from app.autonomy_service import GrowthMandateService
from app.config import get_settings
from app.distribution_play_service import InMemoryDistributionPlayService
from app.distribution_policy import DISTRIBUTION_IDENTITY_REQUIRED
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE as REGISTRY
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_draft_scope import find_group_draft_scope
from app.telegram_group_format import choose_group_format
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_processed_targets import POOL_DRAFTS
from app.workspace_llm_attribution import scheduled_workspace_llm_work

QUERY = "How do you prepare for your first meetup?"
STATEMENT = "I have just finished the first chapter of the book."


class Member(ReadOnlyClient):
    def __init__(self, uid, message):
        super().__init__(uid=uid)
        self.message = message

    async def get_entity(self, handle):
        self.calls.append(handle)
        return types.Channel(
            id=56000 + int(handle.split("_")[-1]), title="", photo=None,
            date=None, megagroup=True, username=handle[1:],
            participants_count=5 if self.case == "shrunk" else None,
        )

    async def get_messages(self, entity, limit):
        assert limit == 1
        self.calls.append(("messages", limit))
        return [SimpleNamespace(id=entity.id - 56000 + 80, message=self.message, out=False)]


@pytest.mark.parametrize("case", [
    "joined", "own", "own_behind_notice", "newer", "edited", "forward", "same_id",
])
async def test_extra_sender_skips_only_newer_service_events(case):
    client = Member(1002, QUERY)
    post = SimpleNamespace(handle="fiction_0", peer_id=56000, message_id=80, excerpt=QUERY)
    peer = types.PeerChannel(post.peer_id)
    notice = types.MessageService(
        id=80 if case == "same_id" else 82, peer_id=peer, date=datetime.now(UTC),
        action=types.MessageActionChatAddUser([1001]),
    )
    original = SimpleNamespace(
        id=80, peer_id=peer, message=STATEMENT if case == "edited" else QUERY, fwd_from=case == "forward",
    )
    own = SimpleNamespace(id=81, peer_id=peer, message=STATEMENT, out=True)
    older = [original]
    if case == "own_behind_notice":
        older.insert(0, own)
    elif case == "newer":
        older.insert(0, SimpleNamespace(id=81, peer_id=peer, message=QUERY))
    client.get_messages = AsyncMock(side_effect=[[own if case == "own" else notice], older])
    restrictions = SimpleNamespace(get=lambda *_: None)
    status = await targets._check_group(client, post, restrictions, UUID(int=5))
    assert status == ("READY" if case == "joined" else "TARGET_CHANGED")
    reads = [call.kwargs for call in client.get_messages.await_args_list]
    expected = [{"limit": 1}]
    if case not in {"own", "same_id"}:
        expected.append({"limit": 3, "offset_id": 82})
    assert reads == expected


def setup_groups(e, monkeypatch, *, text=QUERY, count=2, size=100):
    pid, now = str(e.product), datetime.now(UTC)
    plan = e.store.get("distribution_play_generation", pid)
    mapping = e.store.get("audience_distribution_map", pid)
    account = TelegramCommunityRestrictionMemory(e.store)
    e.store.put("autonomous_opportunity_refresh", pid, {
        "product_id": pid, "status": "REFRESHED", "telegram_preflight_project_id": e.project_id,
        "attempted_at": (now - timedelta(milliseconds=100)).isoformat(),
        "last_success_at": now.isoformat(), "next_attempt_at": (now + timedelta(hours=6)).isoformat(),
    })
    for i, row in enumerate(e.rows[:count]):
        native = row["native_snapshot"]
        latest = native["recent_context"][0]
        latest.update(text=text, published_at=(now - timedelta(minutes=3)).isoformat())
        url = latest["url"].rsplit("/", 1)[0]
        native.update(
            surface_kind="GROUP", action_target_url=url, action_target_specific=False,
            action_target_mode="STANDALONE_POST", member_count=size, group_evidence_version=1,
            last_activity_at=latest["published_at"], source_checked_at=now.isoformat(),
            surface_capabilities={"reply": "AVAILABLE", "standalone_post": "AVAILABLE"},
        )
        native.pop("linked_discussion_id")
        row.update(url=url, kind="GROUP")
        e.store.put(REGISTRY, row["id"], row)
        metadata = choose_group_format({**native, "community_fit_pass": True}, url, now=now)
        reply = metadata["action_target_mode"] == "GROUP_REPLY"
        observed = TelegramOpportunityPreflightResult(
            "READY", handle=native["handle"], post_id=latest["message_id"] if reply else None,
            action_target_mode=metadata["action_target_mode"],
        )
        account.observe_preflight(e.project, observed, account_key=account.account_key(e.project))
        metadata["publisher_participation_preflight"] = {
            **observed.public_dict(), "checked_at": now.isoformat(),
        }
        mapping["opportunities"][i].update(kind="GROUP", metadata=metadata)
        plan["plays"][i].update(
            opportunity_kind="GROUP", tactic_id="telegram_group_reply" if reply else "telegram_group_post",
            action_type="REPLY" if reply else "STANDALONE_POST", status="BLOCKED",
            blockers=[DISTRIBUTION_IDENTITY_REQUIRED], selected_identity_id=None,
        )
    plan.update(ready_count=len(e.rows)-count, blocked_count=count)
    e.store.put("distribution_play_generation", pid, plan)
    e.store.put("audience_distribution_map", pid, mapping)
    e.plays = InMemoryDistributionPlayService(e.store).get(e.product).plays
    e.clients = {"old-synthetic-session": Member(1001, text), "new-synthetic-session": Member(1002, text)}
    monkeypatch.setattr(pool, "check_pool_sender", targets.check_pool_sender)
    monkeypatch.setattr(targets, "_new_client", lambda _, secret: e.clients[secret])
    e.writer = Recorder()
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", False)
    monkeypatch.setattr(drafts, "get_llm_provider", lambda **_: e.writer)
    data = e.store.get("product_intake", pid)["product"]
    e.source = SimpleNamespace(id=e.product, status="CONFIRMED", model_dump=lambda mode: data)
    e.enable()


def setup_reviewed_targets(e, monkeypatch, text):
    primary = str(e.plays[0].selected_identity_id)
    # The fixture starts with two verified channel posts. Convert both to
    # group targets only when we have a group conversation to evaluate.
    setup_groups(e, monkeypatch, text=text, count=2 if text else 0)
    identity = e.store.get("distribution_identity", primary)
    identity["profile_config"]["rollout_scope"] = "REVIEWED_TELEGRAM_COMMUNITIES"
    identity["eligibility"] = {
        "allowed_opportunity_kinds": ["CHANNEL", "GROUP"],
        "allowed_actions": ["COMMENT", "REPLY", "STANDALONE_POST"],
    }
    e.store.put("distribution_identity", primary, identity)
    plan = e.store.get("distribution_play_generation", str(e.product))
    for i, play in enumerate(plan["plays"]):
        # Give the second target first place in the real worker portfolio.
        play.update(status="READY", blockers=[], selected_identity_id=primary, priority_score=70 + i)
    plan.update(ready_count=len(e.rows), blocked_count=0)
    e.store.put("distribution_play_generation", str(e.product), plan)
    e.plays = InMemoryDistributionPlayService(e.store).get(e.product).plays
    e.source.budget = e.source.max_cac = None
    monkeypatch.setattr(growth.product_intake_service, "get_product", lambda _: e.source)
    e.tick()


@pytest.mark.parametrize("text,action", [
    (None, "COMMENT"), (QUERY, "REPLY"), (STATEMENT, "STANDALONE_POST"),
])
def test_ready_primary_and_extra_author_only_produce_one_private_preview(ready, monkeypatch, text, action):
    e = ready
    setup_reviewed_targets(e, monkeypatch, text)
    view = e.view()
    assert (view["status"], view["unique_targets"], view["one"], view["two"]) == ("ASSIGNED", 2, 1, 2)
    assert view["assigned_targets"] == 1 and view["draft_only"]
    assert all(p.status == "READY" and p.action_type == action for p in e.plays)
    [assigned] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
    now = datetime.now(UTC)
    binding = pool.draft_assignment(e.store, product_id=e.product, play=assigned, now=now)
    assert binding and binding.candidate.identity.native_account_id == 1002
    wrong_sender = assigned.model_copy(update={"selected_identity_id": UUID(binding.candidate.account_id)})
    assert pool.draft_assignment(e.store, product_id=e.product, play=wrong_sender, now=now) is None
    legacy, publish = AsyncMock(side_effect=AssertionError), AsyncMock(side_effect=AssertionError)
    worker = growth.AutonomousGrowthSweepService(
        store=e.store, mandate_service=GrowthMandateService(e.store),
        drafting_service=SimpleNamespace(auto_prepare=legacy),
        telegram_execution_service=SimpleNamespace(execute=publish),
    )
    with scheduled_workspace_llm_work(True):
        result = asyncio.run(worker.run_once(product_id=e.product))
    [decision] = result.decisions
    assert decision.play_id == assigned.id and decision.outcome == "SKIPPED" and not decision.action_id
    assert not legacy.called and not publish.called and len(e.writer.calls) == 1
    [draft] = e.store.list_namespace(POOL_DRAFTS)
    assert draft["status"] == "READY" and draft["action_type"] == action
    assert draft["assignment_id"] == binding.id and draft["account_id"] == binding.candidate.account_id
    assert draft["author"] == "sender_extra" and draft["community"] == assigned.opportunity_title
    if text:
        assert all(c.calls.count("GetParticipantRequest") == 3 for c in e.clients.values())
    e.tick()
    assert e.view()["status"] == "KEEP_ONE"
    [slot] = e.store.list_namespace("campaign_slot")
    assert slot["distribution_identity_id"] == str(assigned.selected_identity_id)
    assert e.store.get("customer_telegram_connection", e.project_id)["telegram_user_id"] == 1001
    assert not any(e.store.list_namespace(ns) for ns in (
        "telegram_autonomous_join_attempts_v1", "customer_telegram_publish_receipt",
        "distribution_action", "distribution_experiment", "profile_bindings_v1",
    ))


@pytest.mark.parametrize("change", ["slot", "session", "primary_denied", "extra_denied"])
def test_ready_group_cannot_use_stale_assignment_or_lost_access(ready, monkeypatch, change):
    e = ready
    setup_reviewed_targets(e, monkeypatch, QUERY)
    [assigned] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
    if change == "slot":
        [slot] = e.store.list_namespace("campaign_slot")
        e.store.delete("campaign_slot", slot["id"])
    elif change == "session":
        [session] = e.store.list_namespace(SESSION_NAMESPACE)
        e.store.put(SESSION_NAMESPACE, session["id"], {**session, "revision": session["revision"] + 1})
    else:
        key = "old-synthetic-session" if change == "primary_denied" else "new-synthetic-session"
        e.clients[key].case = "denied"
    with scheduled_workspace_llm_work(True):
        result = asyncio.run(drafts.route_pool_draft(
            e.store, product=e.source, play=assigned, mandate=GrowthMandateService(e.store).get(e.product),
        ))
    assert result == (None if change in {"slot", "session"} else "BLOCKED")
    assert not e.writer.calls and not e.store.list_namespace(POOL_DRAFTS)


@pytest.mark.parametrize("text,action", [(QUERY, "REPLY"), (STATEMENT, "STANDALONE_POST")])
def test_real_group_preview_turn_checks_both_accounts_but_never_acquires_send_rights(
    ready, monkeypatch, text, action,
):
    e = ready
    setup_groups(e, monkeypatch, text=text)
    assert all(p.action_type == action and p.selected_identity_id is None for p in e.plays)
    assert all(find_group_draft_scope(e.store, e.product, p) for p in e.plays)
    assert e.view()["unique_targets"] == 2
    assert not any(c.calls for c in e.clients.values())
    e.tick()
    view = e.view()
    assert (view["status"], view["one"], view["two"]) == ("ASSIGNED", 1, 2), view
    assert all(c.calls.count("GetParticipantRequest") == 2 for c in e.clients.values())
    [assigned] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
    legacy, publish = AsyncMock(side_effect=AssertionError), AsyncMock(side_effect=AssertionError)
    worker = growth.AutonomousGrowthSweepService(
        store=e.store, mandate_service=GrowthMandateService(e.store),
        drafting_service=SimpleNamespace(prepare_telegram_group_review=legacy),
        telegram_execution_service=SimpleNamespace(execute=publish),
    )
    with scheduled_workspace_llm_work(True):
        result = asyncio.run(worker._prepare_group_for_review(
            UUID(int=12), GrowthMandateService(e.store).get(e.product), e.source, assigned,
        ))
    assert result and result.outcome == "SKIPPED", result
    assert not result.action_id and not legacy.called and not publish.called
    assert all(c.calls.count("GetParticipantRequest") == 3 for c in e.clients.values())
    assert len(e.writer.calls) == 1
    [draft] = e.store.list_namespace(POOL_DRAFTS)
    assert draft["author"] == "sender_extra" and draft["action_type"] == action
    assert draft["community"] == assigned.opportunity_title
    assert not growth.group_review_candidate(e.store, e.product, assigned)
    e.tick()
    assert e.view()["status"] == "KEEP_ONE" and len(e.writer.calls) == 1
    assert not any(e.store.list_namespace(ns) for ns in (
        "telegram_autonomous_join_attempts_v1", "customer_telegram_publish_receipt",
        "distribution_action", "distribution_experiment", "profile_bindings_v1",
    ))


def test_group_and_linked_channel_share_one_slot(ready, monkeypatch):
    e = ready
    setup_groups(e, monkeypatch, count=1)
    row = e.rows[1]
    row["native_snapshot"]["linked_discussion_id"] = 56000
    e.store.put(REGISTRY, row["id"], row)
    mapping = e.store.get("audience_distribution_map", str(e.product))
    mapping["opportunities"][1]["metadata"]["linked_discussion_id"] = 56000
    e.store.put("audience_distribution_map", str(e.product), mapping)
    snap = pool._capture(*e.args, datetime.now(UTC), None)
    assert {post.mode for post in snap.posts.targets} == {"GROUP_REPLY", "CHANNEL_COMMENT"}
    e.tick()
    view = e.view()
    assert (view["status"], view["unique_targets"], view["one"], view["two"]) == ("KEEP_ONE", 1, 1, 1)
    assert not e.state()["binding"] and not e.clients["new-synthetic-session"].calls


@pytest.mark.parametrize("case", [
    "pending", "small", "shrunk", "primary_denied", "join", "new_message", "alias",
])
def test_group_cannot_bypass_pending_denial_join_or_changed_context(ready, monkeypatch, case):
    e = ready
    setup_groups(e, monkeypatch, size=5 if case == "small" else 100)
    primary, extra = e.clients.values()
    if case == "pending":
        seed_plan(e.store, e.plays[0].model_copy(update={"action_type": "STANDALONE_POST"}),
                  target_url="https://t.me/fiction_0", prepared_at=datetime.now(UTC))
    elif case == "primary_denied":
        primary.case = "denied"
    elif case == "shrunk":
        primary.case = "shrunk"
    elif case == "join":
        extra.case = "join"
    elif case == "alias":
        e.store.put(targets.ALIAS_NAMESPACE, "TELEGRAM:CHANNEL:56000:80", {
            "key": "TELEGRAM:CHANNEL:56000:80", "status": "CONFLICT", "origins": [],
        })
    e.tick()
    if case == "new_message":
        extra.message = "The next message has arrived."
        [assigned] = [p for p in e.plays if str(p.id) in pool.priority_ids(e.store, e.product)]
        with scheduled_workspace_llm_work(True):
            assert asyncio.run(drafts.route_pool_draft(
                e.store, product=e.source, play=assigned,
                mandate=GrowthMandateService(e.store).get(e.product),
            )) == "BLOCKED"
    else:
        assert not e.state().get("binding")
    if case in {"primary_denied", "small", "shrunk", "alias", "pending"}:
        assert not extra.calls
    assert not e.store.list_namespace(POOL_DRAFTS) and not e.writer.calls
