"""Offline coverage of the pilot's target checks. No messages or account changes."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from telethon import errors, types
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantRequest
from test_workspace_pool_candidates import setup as setup
from test_workspace_telegram_pool_routes import env as env

from app import workspace_pool_targets as module
from app.community_catalog import CommunityIdentity
from app.community_targets import AccountIdentity, CommunityTargets, TargetCandidate
from app.product_revisions import product_revision
from app.project_profile_assignments import CLAIMS
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_decisions import audience_revision
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE as REGISTRY
from app.workspace_pool_targets import PoolAccess, collect_pool_targets


def seed_targets(store, project_id: UUID, *, now: datetime, publisher_ids=(101, 102), count=2, ready=True):
    """Project-scoped typed observations with independent per-sender P4 rights."""
    product_id = store.get("customer_acquisition_projects", str(project_id))["product_id"]
    store.put_if_absent(
        "product_intake", product_id,
        {"product": {"id": product_id, "status": "CONFIRMED", "name": "Example"}},
    )
    store.put_if_absent("icp_generation", product_id, {"icps": [{"title": "Reading"}]})
    intake = store.get("product_intake", product_id)
    product = {**intake["product"], "status": "CONFIRMED"}
    store.put("product_intake", product_id, {**intake, "product": product})
    rows = []
    for index in range(count):
        handle, peer, message = f"fiction_{index}", 56000 + index, 80 + index
        url = f"https://t.me/{handle}/{message}"
        row = {
            "id": f"{product_id}:entity:{peer}", "product_id": product_id, "kind": "CHANNEL",
            "audience_fit": {
                "status": "CONFIRMED", "product_revision_id": product_revision(product),
                "audience_revision_id": audience_revision(store, product_id),
            },
            "native_snapshot": {
                "native_research_status": "VERIFIED", "surface_kind": "CHANNEL",
                "telegram_entity_id": peer, "telegram_peer_type": "CHANNEL",
                "source_checked_at": now.isoformat(), "access_state": "PUBLIC",
                "handle": handle, "surface_capabilities": {"comment": "AVAILABLE"},
                "linked_discussion_id": 57000 + index,
                "action_target_url": url, "action_target_specific": True,
                "action_target_mode": "CHANNEL_COMMENT", "actionability": "NEEDS_PREFLIGHT",
                "recent_context": [{
                    "message_id": message, "text": f"Example post {index}",
                    "published_at": now.isoformat(), "url": url,
                }],
            },
        }
        store.put(REGISTRY, row["id"], row)
        rows.append(row)
        if ready:
            post = TargetCandidate(CommunityIdentity(peer, "CHANNEL", "CHANNEL"), "COMMENT", message)
            for sender in publisher_ids:
                CommunityTargets(store).record_access(
                    AccountIdentity(sender), post, read_state="ALLOWED", write_state="ALLOWED",
                    checked_at=now, expires_at=now + timedelta(hours=1), expected_revision=0,
                )
    return tuple(rows)


@pytest.fixture
def world():
    store = MemoryRuntimeStateStore()
    project = uuid4()
    store.put("customer_acquisition_projects", str(project), {"id": str(project), "product_id": str(uuid4())})
    return store, project, datetime.now(UTC)


def read(world, **kwargs):
    store, project, now = world
    return collect_pool_targets(store, project_id=project, publisher_ids=(101, 102), now=now, **kwargs)


def test_partial_coverage_does_not_transfer_rights_or_modify_store(world):
    store, project, now = world
    seed_targets(store, project, now=now, publisher_ids=(101,))
    before = deepcopy(store._payloads)
    snapshot = read(world)
    assert len(snapshot.targets) == snapshot.observed == 2
    assert snapshot.reasons == {"ACCESS_UNVERIFIED": 2}
    for post in snapshot.targets:
        assert post.eligible_ids == (101,) and post.check_ids == (102,)
        assert post.access_reasons == ("ACCESS_UNVERIFIED",)
        assert post.valid_until == now + timedelta(minutes=15)
        assert post.source_until == now + timedelta(minutes=30)
        assert post.key == f"{project}:TELEGRAM:CHANNEL:{post.peer_id}:POST:{post.message_id}"
    assert snapshot.fingerprint == read(world).fingerprint
    assert store._payloads == before


@pytest.mark.parametrize("age, ready", [(899, True), (900, False), (1200, False), (1799, False)])
def test_p4_access_is_bounded_by_pool_sender_ttl(world, age, ready):
    store, project, now = world
    seed_targets(store, project, now=now, count=1, publisher_ids=(101,))
    before = deepcopy(store._payloads)
    as_of = now + timedelta(seconds=age)
    post, = read((store, project, as_of)).targets
    assert post.eligible_ids == ((101,) if ready else ())
    assert post.check_ids == ((102,) if ready else (101, 102))
    assert post.source_until == now + timedelta(minutes=30)
    assert post.sender_deadlines == (((101, now + timedelta(minutes=15)),) if ready else ())
    assert not post.can_schedule(101, now + timedelta(minutes=15))
    assert store._payloads == before


def test_expired_native_snapshot_requires_new_source_even_with_recent_sender_access(world):
    store, project, now = world
    seed_targets(store, project, now=now, count=1, ready=False)
    target = read(world).targets[0].candidate
    checked_at = now + timedelta(minutes=25)
    CommunityTargets(store).record_access(
        AccountIdentity(101), target, read_state="ALLOWED", write_state="ALLOWED",
        checked_at=checked_at, expires_at=checked_at + timedelta(minutes=15), expected_revision=0,
    )
    snapshot = read((store, project, now + timedelta(minutes=30)))
    assert not snapshot.targets
    assert snapshot.reasons == {"TARGET_STALE": 1}


@pytest.mark.parametrize("access, ready", [("ALLOWED", True), ("UNKNOWN", False)])
def test_pool_retains_shorter_p4_deadline_and_requires_proven_access(world, access, ready):
    store, project, now = world
    seed_targets(store, project, now=now, count=1, ready=False)
    original, = read(world).targets
    expiry = now + timedelta(minutes=5)
    CommunityTargets(store).record_access(
        AccountIdentity(101), original.candidate, read_state=access, write_state=access,
        checked_at=now, expires_at=expiry, expected_revision=0,
    )
    checked, = read(world).targets
    assert checked.eligible_ids == ((101,) if ready else ())
    assert checked.sender_deadlines == (((101, expiry),) if ready else ())
    expired, = read((store, project, expiry)).targets
    assert not expired.eligible_ids and expired.check_ids == (101, 102)


@pytest.mark.parametrize("short_lived", [101, 102])
def test_shorter_sender_check_cannot_shorten_other_senders_slots(world, short_lived):
    store, project, now = world
    seed_targets(store, project, now=now, count=1)
    other = 203 - short_lived
    # The other author is still in cooldown for ten minutes.
    store.put("customer_telegram_publish_receipt", "r", {
        "outcome": "EXECUTED", "created_at": (now - timedelta(minutes=80)).isoformat(),
        "metadata": {"telegram_user_id": other, "action_type": "COMMENT", "target_username": "other"},
    })
    post, = read(world).targets
    early = now + timedelta(minutes=5)
    evidence = PoolAccess(
        publisher_id=short_lived, key=post.key, snapshot_id=post.snapshot_id,
        checked_at=now, valid_until=early, status="READY",
    )
    checked, = read(world, evidence=(evidence,)).targets
    assert checked.eligible_ids == (101, 102)
    assert checked.valid_until == early
    assert checked.can_schedule(short_lived, now)
    assert not checked.can_schedule(short_lived, early)
    assert checked.can_schedule(other, now + timedelta(minutes=10))
    assert not checked.can_schedule(other, checked.source_until)
    assert not checked.can_schedule(103, now)


@pytest.mark.parametrize("change", [
    "untyped", "wrong_mode", "old_check", "future_check", "old_post", "wrong_url", "wrong_id",
    "missing_link", "not_latest", "rejected", "different_product", "different_audience", "restricted",
    "claimed", "unknown", "prepared_by_other", "prohibited", "conflict", "ban", "pending", "cadence",
])
def test_invalid_or_taken_evidence_is_never_a_target(world, change):
    store, project, now = world
    row, = seed_targets(store, project, count=1, now=now)
    native = row["native_snapshot"]
    post, = read(world).targets
    if change == "untyped":
        del native["telegram_peer_type"]
    elif change == "wrong_mode":
        native["action_target_mode"] = "STANDALONE_POST"
    elif change in {"old_check", "future_check"}:
        age = timedelta(minutes=-32 if change == "old_check" else 1)
        native["source_checked_at"] = (now + age).isoformat()
    elif change == "old_post":
        native["recent_context"][0]["published_at"] = (now - timedelta(days=15)).isoformat()
    elif change == "wrong_url":
        native["action_target_url"] = "https://example.com/nope"
    elif change == "wrong_id":
        native["recent_context"][0]["message_id"] += 1
    elif change == "missing_link":
        del native["linked_discussion_id"]
    elif change == "not_latest":
        native["recent_context"].append({**native["recent_context"][0], "message_id": 321})
    elif change == "rejected":
        row["audience_fit"]["status"] = "REJECTED"
    elif change == "different_product":
        row["audience_fit"]["product_revision_id"] = "wrong"
    elif change == "different_audience":
        row["audience_fit"]["audience_revision_id"] = "wrong"
    elif change == "restricted":
        store.put("telegram_community_restriction", "r", {
            "project_id": str(project), "community_handle": "fiction_0",
        })
    elif change in {"claimed", "unknown"}:
        store.put(CLAIMS, "c", {"status": change.upper(), "project_id": str(project), "target_key": post.key})
    elif change == "prepared_by_other":
        store.put("distribution_experiment", "x", {"product_id": row["product_id"], "action_id": "y"})
        store.put("distribution_action", "y", {
            "action_type": "COMMENT", "platform": "TELEGRAM", "target_url": post.url, "status": "PREPARED",
            "distribution_identity_id": str(uuid4()),
        })
    elif change == "prohibited":
        native["about"] = "No advertising"
    elif change == "conflict":
        store.put(REGISTRY, "other", {**row, "id": "other"})
    elif change == "ban":
        CommunityTargets(store).record_restriction(
            restriction_id=uuid4(), scope="ACCOUNT", community=post.candidate.community,
            account=AccountIdentity(101), project_id=project, reason_code="ACCOUNT_BANNED_IN_COMMUNITY",
            source="HUMAN", observed_at=now,
        )
    elif change == "pending":
        store.put("workspace_pool_comment_drafts_v1", "r", {
            "status": "RESERVED", "product_id": row["product_id"], "peer_id": post.peer_id,
            "target_url": post.url, "id": "r",
        })
    elif change == "cadence":
        store.put("customer_telegram_publish_receipt", "r", {
            "outcome": "EXECUTED", "created_at": now.isoformat(),
            "metadata": {"telegram_user_id": 101, "action_type": "COMMENT", "target_username": "fiction_0"},
        })
    store.put(REGISTRY, row["id"], row)
    assert not read(world).targets


def test_legacy_community_ready_or_revoked_fields_never_prove_post_rights(world):
    store, project, now = world
    row, = seed_targets(store, project, count=1, now=now, ready=False)
    store.put("telegram_publisher_access", f"{project}:fiction_0", {
        "project_id": str(project), "community_handle": "fiction_0", "checked_at": now.isoformat(),
        "status": "READY",
    })
    snapshot = read(world)
    original, = snapshot.targets
    assert not original.eligible_ids and original.check_ids == (101, 102)
    evidence = (PoolAccess(
        publisher_id=101, key=original.key, snapshot_id=original.snapshot_id,
        status="READY", checked_at=now, valid_until=now + timedelta(minutes=5),
    ),)
    assert read(world, evidence=evidence).targets[0].eligible_ids == (101,)
    assert not read((store, project, now + timedelta(minutes=6)), evidence=evidence).targets[0].eligible_ids
    changed = deepcopy(row)
    changed["native_snapshot"]["recent_context"][0]["text"] = "Edited post"
    store.put(REGISTRY, row["id"], changed)
    assert not read(world, evidence=evidence).targets[0].eligible_ids
    assert not store.replace_snapshots([*snapshot.guards, ("pilot", "assignment", None, {"ok": True})])


def test_unknown_or_shared_product_is_rejected(world):
    store, project, now = world
    row, = seed_targets(store, project, now=now, count=1)
    store.put("customer_acquisition_projects", "another", {"id": "other", "product_id": row["product_id"]})
    with pytest.raises(ValueError, match="PROJECT_NOT_FOUND"):
        read(world)


def test_sender_format_and_account_cooldown_checked_independently(world):
    store, project, now = world
    seed_targets(store, project, now=now)
    store.put("customer_telegram_publish_receipt", "r", {
        "outcome": "EXECUTED", "created_at": (now - timedelta(minutes=59)).isoformat(),
        "metadata": {"telegram_user_id": 101, "action_type": "COMMENT", "target_username": "different"},
    })
    assert all(t.eligible_ids == (102,) for t in read(world).targets)
    limited = read(world, formats={102: frozenset({"STANDALONE"})})
    assert all(not t.eligible_ids for t in limited.targets)
    assert limited.reasons == {"FORMAT_UNAVAILABLE": 2, "CADENCE": 2}


class ReadOnlyClient:
    """Real Telegram object shape, no available login or mutation methods."""

    def __init__(self, *, uid=1002, case="ready"):
        self.uid = uid
        self.case = case
        self.calls = []

    async def connect(self):
        self.calls.append("connect")

    async def disconnect(self):
        self.calls.append("disconnect")

    async def get_me(self):
        self.calls.append("get_me")
        username = "sender_primary" if self.uid == 1001 else "sender_extra"
        return SimpleNamespace(id=999 if self.case == "account" else self.uid, username=username)

    async def get_entity(self, handle):
        self.calls.append(handle)
        if self.case == "offline":
            raise RuntimeError("untrusted transport message")
        index = int(handle.split("_")[-1])
        return types.Channel(
            id=1234 if self.case == "peer" else 56000 + index, title="", photo=None,
            date=None, broadcast=True, username=handle[1:],
        )

    async def get_messages(self, entity, limit):
        self.calls.append(("messages", limit))
        index = entity.id - 56000
        return [SimpleNamespace(
            id=8000 if self.case == "post" else 80 + index,
            message="changed" if self.case == "edited" else f"Example post {index}",
            replies=SimpleNamespace(comments=True, channel_id=57000 + index),
        )]

    async def __call__(self, request):
        self.calls.append(type(request).__name__)
        if isinstance(request, GetFullChannelRequest):
            if self.case == "flood":
                raise errors.FloodWaitError(request, 2400)
            linked = 67890 if self.case == "discussion" else request.channel.id + 1000
            return SimpleNamespace(
                full_chat=SimpleNamespace(linked_chat_id=linked),
                chats=[SimpleNamespace(id=linked, megagroup=True, join_to_send=True)],
            )
        if isinstance(request, GetParticipantRequest):
            if self.case == "join":
                raise errors.UserNotParticipantError(request)
            if self.case == "denied":
                raise errors.UserBannedInChannelError(request)
            if self.case == "missing_participant":
                return SimpleNamespace()
            return SimpleNamespace(participant=SimpleNamespace(banned_rights=None))
        pytest.fail("unexpected Telegram request")


@pytest.fixture
def live(env, setup, monkeypatch):
    project = UUID(env.project_id)
    rows = seed_targets(env.store, project, now=setup.now, publisher_ids=(1001, 1002), ready=False)
    fake = ReadOnlyClient()
    senders = setup.read()
    sessions = []

    def connect(_app, session):
        sessions.append(session)
        return fake

    monkeypatch.setattr(module, "_new_client", connect)

    def collect(evidence=()):
        return collect_pool_targets(
            env.store, project_id=project, publisher_ids=(1001, 1002), now=setup.now, evidence=evidence,
        )

    async def check(snapshot=None, *, allowed=lambda: True):
        sender = senders.current if fake.uid == 1001 else senders.pool[0]
        return await module.check_pool_sender(
            *setup.args, sender, snapshot or collect(), still_allowed=allowed, now=setup.now,
        )

    return SimpleNamespace(
        client=fake, check=check, collect=collect, sessions=sessions, rows=rows, project=project,
    )


async def test_opt_in_check_binds_real_sender_and_post_without_changing_storage(env, live):
    before = deepcopy(env.store._payloads)
    assert await live.check(allowed=lambda: False) == ()
    assert live.sessions == []
    snapshot = live.collect()
    fake = replace(snapshot.targets[0], url="https://t.me/untrusted/123")
    extra = await live.check(replace(snapshot, targets=(fake,)))
    assert live.sessions == ["new-synthetic-session"]
    assert live.client.calls == [
        "connect", "get_me", "@fiction_0", ("messages", 1), "GetFullChannelRequest",
        "GetParticipantRequest", "disconnect",
    ]
    assert len(extra) == 1 and extra[0].status == "READY"
    restored = PoolAccess.model_validate(extra[0].model_dump(mode="json"))
    partial = live.collect((restored,))
    assert partial.targets[0].eligible_ids == (1002,) and partial.targets[0].check_ids == (1001,)
    assert partial.targets[1].eligible_ids == ()
    live.client.uid = 1001
    primary = await live.check(partial)
    assert live.sessions[-1] == "old-synthetic-session"
    assert len(primary) == 2
    full = live.collect((*extra, *primary))
    assert full.targets[0].eligible_ids == (1001, 1002)
    assert full.targets[1].eligible_ids == (1001,)
    assert env.store._payloads == before


@pytest.mark.parametrize(("case", "status"), [
    ("account", "ACCOUNT_CHANGED"), ("peer", "TARGET_CHANGED"), ("discussion", "TARGET_CHANGED"),
    ("post", "TARGET_CHANGED"), ("edited", "TARGET_CHANGED"), ("join", "JOIN_REQUIRED"),
    ("denied", "NO_WRITE_ACCESS"), ("offline", "PRECHECK_FAILED"), ("flood", "FLOOD_WAIT"),
    ("missing_participant", "PRECHECK_FAILED"),
])
async def test_remote_failure_cannot_give_access_or_leak_provider_details(live, case, status):
    live.client.case = case
    result = await live.check()
    assert result and {r.status for r in result} == {status}
    assert "untrusted" not in repr(result)
    assert live.client.calls[-1] == "disconnect"
    assert not any(post.eligible_ids for post in live.collect(result).targets)
    if case == "flood":
        assert live.client.calls.count("GetFullChannelRequest") == 1
        assert await live.check() == ()
        assert live.collect().reasons["FLOOD_WAIT"] == 2
        assert len(live.sessions) == 1


async def test_revocation_before_login_and_stale_source_no_longer_checked(env, live):
    calls = iter([True, True, True, False])
    assert await live.check(allowed=lambda: next(calls)) == ()
    snapshot = live.collect()
    for row in live.rows:
        env.store.delete(REGISTRY, row["id"])
    assert await live.check(snapshot) == ()
    assert live.sessions == []


async def test_hard_denial_survives_access_expiry_and_author_change(env, setup, live):
    live.client.case = "denied"
    assert {r.status for r in await live.check()} == {"NO_WRITE_ACCESS"}
    # Even an otherwise successful independent author is not a workaround.
    snapshot = collect_pool_targets(
        env.store, project_id=live.project, publisher_ids=(1001,), now=setup.now + timedelta(minutes=16),
    )
    assert snapshot.targets == () and snapshot.reasons == {"RESTRICTED": 2}
    assert await live.check() == ()


async def test_display_name_not_used_to_match_a_primary_without_a_username(env, setup, monkeypatch):
    previous = env.store.get("customer_telegram_connection", env.project_id)
    env.store.put("customer_telegram_connection", env.project_id, {
        **previous, "username": None, "display_name": "Nikolay",
    })
    # The sender is authenticated by the immutable Telegram account id.
    primary = setup.read().current
    assert primary.username is None
    project = UUID(env.project_id)
    seed_targets(env.store, project, now=setup.now, publisher_ids=(1001, 1002), ready=False)
    snapshot = collect_pool_targets(
        env.store, project_id=project, publisher_ids=(1001, 1002), now=setup.now,
    )
    fake = ReadOnlyClient(uid=1001)
    monkeypatch.setattr(module, "_new_client", lambda *_: fake)
    result = await module.check_pool_sender(
        *setup.args, primary, snapshot, now=setup.now, still_allowed=lambda: True,
    )
    assert len(result) == 2 and all(r.status == "READY" for r in result)


@pytest.mark.parametrize("reason", ["legacy", "group", "recent_send", "prior_name"])
def test_linked_discussion_cannot_escape_a_block_or_recent_send(world, reason):
    store, project, now = world
    first, second = seed_targets(store, project, now=now)
    linked = first["native_snapshot"]["linked_discussion_id"]
    second["native_snapshot"]["linked_discussion_id"] = linked
    store.put(REGISTRY, second["id"], second)
    if reason == "legacy":
        store.put("telegram_community_restriction", "known", {
            "project_id": str(project), "community_handle": "fiction_0",
        })
    elif reason == "group":
        CommunityTargets(store).record_restriction(
            restriction_id=uuid4(), scope="PROJECT", project_id=project,
            community=CommunityIdentity(linked, "GROUP", "CHANNEL"),
            reason_code="PROJECT_RESTRICTION", source="HUMAN", observed_at=now,
        )
    elif reason == "recent_send":
        store.put("customer_telegram_publish_receipt", "r", {
            "outcome": "EXECUTED", "created_at": (now - timedelta(hours=3)).isoformat(),
            "metadata": {"telegram_user_id": 101, "remote_peer_id": linked, "action_type": "COMMENT"},
        })
    else:
        first["aliases"] = ["handle:old_fiction"]
        store.put(REGISTRY, first["id"], first)
        store.put("telegram_community_restriction", "old", {
            "project_id": str(project), "community_handle": "old_fiction",
        })
    assert not read(world).targets
