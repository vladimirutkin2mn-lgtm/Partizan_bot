"""Read-only comparison of the current search inventory and P3/P4/P5 supply."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_customer_growth_plan import _forbid_external_calls, _forbid_writes
from test_customer_growth_plan import make_owner as make_owner
from test_project_growth_supply import REQUEST, make_managed_owner
from test_project_profile_allocation import CANDIDATES, COMMUNITY

import app.community_catalog_routes as routes
from app.community_catalog import (
    CommunityCatalog,
    CommunityIdentity,
    FactAttributes,
    FitAssessment,
    FitContext,
)
from app.community_targets import ACCESS_NAMESPACE, AccountIdentity, CommunityTargets, TargetCandidate
from app.config import get_settings
from app.main import app
from app.operator_auth import OPERATOR_KEY_HEADER
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE as REGISTRY

HEADERS = {OPERATOR_KEY_HEADER: "fixture-key"}


@pytest.fixture
def calendar(make_owner, monkeypatch):
    owner, config, settings, start = make_managed_owner(make_owner, monkeypatch)
    settings.operator_api_key = SecretStr(HEADERS[OPERATOR_KEY_HEADER])
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: owner.store)
    url = f"/v1/operator/community-catalog/{owner.project_id}/coverage"
    return owner, config, settings, start, url


def _message(post, at):
    return {
        "message_id": post.post_id, "text": "private-fixture-text",
        "published_at": at.isoformat(), "url": f"https://t.me/synthetic_peer/{post.post_id}",
    }


@pytest.fixture
def sample(calendar):
    owner, config, settings, start, url = calendar
    row = {
        "id": "synthetic-row", "product_id": owner.product_id, "kind": "CHANNEL",
        "audience_fit": {"status": "CONFIRMED", "product_revision_id": config["product_revision"],
                         "audience_revision_id": config["segment_revision"]},
        "native_snapshot": {
            "native_research_status": "VERIFIED", "surface_kind": "CHANNEL",
            "telegram_entity_id": COMMUNITY.peer_id, "telegram_peer_type": "CHANNEL",
            "source_checked_at": start.isoformat(), "access_state": "READY",
            "handle": "synthetic_peer", "surface_capabilities": {"comment": "AVAILABLE"},
            "action_target_url": _message(CANDIDATES[0], start)["url"], "action_target_specific": True,
            "action_target_mode": "CHANNEL_COMMENT", "actionability": "NEEDS_PREFLIGHT",
            "recent_context": [_message(CANDIDATES[0], start)],
        },
    }
    owner.store.put(REGISTRY, row["id"], row)
    return owner, row, url, settings


def _read(sample, monkeypatch):
    owner, _, url, _ = sample
    before = deepcopy(owner.store._payloads)
    with monkeypatch.context() as guard:
        _forbid_external_calls(guard)
        _forbid_writes(guard, owner.store)
        result = owner.client.get(url + "?compare_schedule_days=30", headers=HEADERS)
    assert result.status_code == 200, result.text
    assert owner.store._payloads == before
    assert "no-store" in result.headers["cache-control"]
    for value in (owner.product_id, owner.project_id, "private-fixture-text", "synthetic-row",
                  str(COMMUNITY.peer_id), "520001", str(CANDIDATES[0].post_id), "fixture-key"):
        assert value not in result.text
    assert result.json()["legacy_rows_auto_migrated"] == 0
    return result.json()["schedule_comparison"]


def test_same_project_same_slots_no_second_count_no_legacy_import(sample, monkeypatch):
    owner, row, url, settings = sample
    assert owner.client.get(url + "?compare_schedule_days=30").status_code == 401
    assert owner.client.get(url + "?compare_schedule_days=0", headers=HEADERS).status_code == 422
    ordinary = owner.client.get(url, headers=HEADERS)
    assert ordinary.status_code == 200 and "schedule_comparison" not in ordinary.json()
    quote = owner.preview(REQUEST)["quote"]
    assert _read(sample, monkeypatch) == {
        "fresh_confirmed_posts": 1, "catalog_capacity_by_profiles": [0, 1, 2, 2],
        "matched_capacity_by_profiles": [0, 1, 1, 1],
        "execution_authorized": False, "evaluated": 0, "paid_searches": 0,
    }
    assert owner.preview(REQUEST)["quote"] == quote
    # A newer post has no P4 access. Do not fall back to either older post.
    snapshot = row["native_snapshot"]
    start = datetime.fromisoformat(snapshot["source_checked_at"])
    newest = _message(CANDIDATES[2], start)
    snapshot["recent_context"].extend([newest, _message(CANDIDATES[1], start)])
    snapshot["action_target_url"] = newest["url"]
    owner.store.put(REGISTRY, row["id"], row)
    result = _read(sample, monkeypatch)
    assert result["fresh_confirmed_posts"] == 1
    assert result["matched_capacity_by_profiles"] == [0, 0, 0, 0]
    assert result["catalog_capacity_by_profiles"] == [0, 1, 2, 2]
    settings.project_growth_supply_json = None
    assert _read(sample, monkeypatch) is None


@pytest.mark.parametrize("reason", [
    "untyped", "stale", "future", "not_verified", "wrong_product", "bad_message_id", "duplicate_peer",
    "stale_decision", "rejected", "unconfirmed", "handle_conflict", "no_p4_access", "revoked",
    "duplicate_post", "older_post", "future_post", "stale_check", "closed", "forbidden", "mismatched_url",
    "standalone",
])
def test_legacy_row_cannot_create_availability(sample, monkeypatch, reason):
    owner, row, _, _ = sample
    snapshot = row["native_snapshot"]
    if reason == "untyped":
        snapshot.pop("telegram_peer_type")
        row["metadata"] = {"telegram_peer_type": "CHANNEL"}
    elif reason in ("stale", "future"):
        delta = timedelta(days=-1 if reason == "stale" else 1)
        snapshot["source_checked_at"] = (datetime.now(UTC) + delta).isoformat()
    elif reason == "duplicate_post":
        snapshot["recent_context"].append({**snapshot["recent_context"][0], "url": None})
    elif reason == "stale_check":
        snapshot["source_checked_at"] = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
    elif reason in ("older_post", "future_post"):
        delta = timedelta(days=-30 if reason == "older_post" else 1)
        snapshot["recent_context"][0]["published_at"] = (datetime.now(UTC) + delta).isoformat()
    elif reason == "closed":
        snapshot["surface_capabilities"]["comment"] = "UNAVAILABLE"
    elif reason == "forbidden":
        snapshot["access_state"] = "WRITE_FORBIDDEN"
    elif reason == "mismatched_url":
        snapshot["action_target_url"] = "https://t.me/synthetic_peer/99"
    elif reason == "standalone":
        snapshot["action_target_mode"] = "STANDALONE_POST"
    elif reason == "not_verified":
        snapshot["native_research_status"] = "RETRYABLE_FAILED"
    elif reason == "wrong_product":
        row["product_id"] = str(uuid4())
    elif reason == "bad_message_id":
        snapshot["recent_context"].append({"message_id": True})
    elif reason == "duplicate_peer":
        owner.store.put(REGISTRY, "duplicate", {**row, "id": "duplicate"})
    elif reason == "stale_decision":
        row["audience_fit"]["audience_revision_id"] = "old"
    elif reason in ("rejected", "unconfirmed"):
        row["audience_fit"]["status"] = "REJECTED" if reason == "rejected" else "UNKNOWN"
    elif reason == "handle_conflict":
        snapshot["handle"] = "synthetic_peer"
        owner.store.put(REGISTRY, "duplicate", {
            **row, "id": "duplicate", "native_snapshot": {**snapshot, "telegram_entity_id": 999},
        })
    elif reason == "no_p4_access":
        owner.store.clear_namespace(ACCESS_NAMESPACE)
    elif reason == "revoked":
        CommunityCatalog(owner.store).revoke_permission("license", expected_revision=1, now=datetime.now(UTC))
    owner.store.put(REGISTRY, row["id"], row)
    result = _read(sample, monkeypatch)
    independent_block = reason in ("no_p4_access", "revoked")
    assert result["fresh_confirmed_posts"] == int(independent_block)
    assert result["matched_capacity_by_profiles"] == [0, 0, 0, 0]
    assert result["catalog_capacity_by_profiles"] == ([0, 0, 0, 0] if independent_block else [0, 1, 2, 2])


def test_changed_observation_during_comparison_returns_conflict(sample, monkeypatch):
    owner, _, url, _ = sample
    read = owner.store.list_namespace
    calls = 0

    def changing(namespace, **kwargs):
        nonlocal calls
        rows = read(namespace, **kwargs)
        if namespace == REGISTRY:
            calls += 1
            if calls > 1:
                return []
        return rows

    monkeypatch.setattr(owner.store, "list_namespace", changing)
    result = owner.client.get(url + "?compare_schedule_days=30", headers=HEADERS)
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "CATALOG_SNAPSHOT_CHANGED"


def test_native_snapshot_to_scoped_schedule_and_historical_exclusion(calendar, monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID

    from telethon.tl.types import Channel, ChatPhotoEmpty

    from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
    from app.distribution_types import DistributionPlatform, OpportunityKind
    from app.platform_discovery import PlatformDiscoveryRequest
    from app.search import DiscoveryQuery, SourceClass
    from app.telegram_research import TelethonTelegramResearchTransport

    owner, config, settings, _, url = calendar
    sample = owner, None, url, settings
    now = datetime.now(UTC)
    entity = Channel(
        id=COMMUNITY.peer_id, date=now, title="Synthetic", photo=ChatPhotoEmpty(),
        username="synthetic_peer", broadcast=True,
    )
    message = SimpleNamespace(id=CANDIDATES[0].post_id, message="private-fixture-text", date=now)
    snapshot = TelethonTelegramResearchTransport(
        api_id=1, api_hash="fixture", session_string="fixture",
    )._snapshot(entity, SimpleNamespace(full_chat=SimpleNamespace(linked_chat_id=999)), [message], query="")
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=owner.store, use_default_research_connector=False)
    adapter._product_id = UUID(owner.product_id)
    adapter._source_revision = config["product_revision"]
    adapter._source_audience_revision = config["segment_revision"]
    request = PlatformDiscoveryRequest(
        DistributionPlatform.TELEGRAM, OpportunityKind.CHANNEL,
        DiscoveryQuery(SourceClass.COMMUNITY, "example"),
    )
    [candidate] = adapter._merge_native_snapshots(request, [], [snapshot])
    candidate.metadata.update(audience_decision="CONFIRMED", community_fit_pass=True)
    before = deepcopy(owner.store.list_namespace(ACCESS_NAMESPACE))
    adapter._remember_community(candidate)
    assert owner.store.list_namespace(ACCESS_NAMESPACE) == before
    assert _read(sample, monkeypatch)["matched_capacity_by_profiles"] == [0, 1, 1, 1]
    CommunityTargets(owner.store).record_history(
        owner.project_id, CANDIDATES[0], status="PROCESSED", receipt_id=uuid4(),
    )
    result = _read(sample, monkeypatch)
    assert result["catalog_capacity_by_profiles"] == [0, 1, 1, 1]
    assert result["matched_capacity_by_profiles"] == [0, 0, 0, 0]


def test_manual_project_pause_also_stops_operator_comparison(sample, monkeypatch):
    owner, *_ = sample
    owner.change_project(autopilot_pause_reason="CUSTOMER")
    assert _read(sample, monkeypatch) is None
    assert owner.preview(REQUEST)["quote"] is None


@pytest.mark.parametrize("independent", [False, True])
def test_filtering_out_unmatched_discussions_preserves_shared_quota(sample, monkeypatch, independent):
    owner, row, _, settings = sample
    config = json.loads(settings.project_growth_supply_json.get_secret_value())
    start = datetime.fromisoformat(config["observed_at"])
    end = datetime.fromisoformat(config["valid_until"])
    group = CommunityIdentity(4567891, "GROUP", "CHANNEL")
    second = CommunityIdentity(4567892, "CHANNEL", "CHANNEL")
    third = CommunityIdentity(4567893, "CHANNEL", "CHANNEL")
    catalog = CommunityCatalog(owner.store)
    config["formats"].append("DISCUSSION")
    peers = (group, second, third) if independent else (group, second)
    for peer in peers:
        config["community_limits"][peer.key] = 1 if peer == group else 3
        facts = catalog.put_facts(
            peer, project_id=owner.project_id, source_id="license", source_revision="v1",
            attributes=FactAttributes(languages=("en",), markets=("US",)), method="fixture_v1",
            verified_at=start, expires_at=end, expected_revision=0, now=start,
        )
        catalog.record_fit(
            FitContext(owner.project_id, owner.product_id, config["product_revision"],
                       config["segment_id"], config["segment_revision"], peer, facts.revision),
            method="fixture_v1", assessment=FitAssessment("CONFIRMED", "manual_review"),
            manual=True, ttl=timedelta(minutes=20), expected_revision=0, now=start,
        )
    settings.project_growth_supply_json = SecretStr(json.dumps(config))
    targets = CommunityTargets(owner.store)

    def allow(native_id, post):
        targets.record_access(
            AccountIdentity(native_id), post, read_state="ALLOWED", write_state="ALLOWED",
            checked_at=start, expires_at=end, expected_revision=0,
        )

    # Two other reviewed discussion paths link both channels to one posting group.
    for native, message_id, peer in ((520001, 51, COMMUNITY), (520003, 52, second)):
        discussion = TargetCandidate(group, "DISCUSSION", message_id)
        origin = TargetCandidate(peer, "COMMENT", message_id * 10)
        targets.record_comment_alias(discussion, origin, verified=True)
        allow(native, discussion)
    second_post = TargetCandidate(second, "COMMENT", 66)
    allow(520002, second_post)
    if independent:
        allow(520003, TargetCandidate(third, "COMMENT", 77))

    # Only the direct posts on the first two channels match the legacy inventory.
    clone = deepcopy(row)
    clone["id"] = "second-row"
    message = _message(second_post, start)
    message["url"] = "https://t.me/second_peer/66"
    clone["native_snapshot"].update(
        telegram_entity_id=second.peer_id, handle="second_peer", recent_context=[message],
        action_target_url=message["url"],
    )
    owner.store.put(REGISTRY, clone["id"], clone)
    result = _read(sample, monkeypatch)
    assert result["fresh_confirmed_posts"] == 2
    # The independent channel increases the full curve only. Clamping the
    # subset to the full curve would still be wrong for this second case.
    assert result["catalog_capacity_by_profiles"] == ([0, 1, 2, 2] if independent else [0, 1, 1, 1])
    assert result["matched_capacity_by_profiles"] == [0, 1, 1, 1]


@pytest.mark.parametrize("change", ["claim", "binding"])
def test_concurrent_profile_use_invalidates_the_shared_projection(sample, monkeypatch, change):
    import app.project_growth_supply as supply
    from app.project_profile_assignments import BINDINGS, CLAIMS

    owner, *_ = sample
    project = owner.project_id
    plan_catalog = supply.plan_catalog
    read, queried = owner.store.get, owner.store.list_namespace
    changed = False

    def competing_reader(*args, **kwargs):
        nonlocal changed
        changed = True
        return plan_catalog(*args, **kwargs)

    def new_binding(ns, key):
        if changed and change == "binding" and ns == BINDINGS:
            return {"project_id": str(uuid4())}
        return read(ns, key)

    def new_claim(ns, **kwargs):
        if changed and change == "claim" and ns == CLAIMS:
            return [{
                "project_id": project, "status": "UNKNOWN", "native_key": "TELEGRAM:520001",
                "slot_at": datetime.now(UTC).isoformat(), "target_key": "already-held",
                "community_key": COMMUNITY.key,
            }]
        return queried(ns, **kwargs)

    monkeypatch.setattr(supply, "plan_catalog", competing_reader)
    monkeypatch.setattr(owner.store, "get", new_binding)
    monkeypatch.setattr(owner.store, "list_namespace", new_claim)
    assert _read(sample, monkeypatch) is None
    assert changed


@pytest.mark.parametrize("expiry", ["observation", "post"])
def test_current_native_evidence_must_last_until_the_slot(sample, monkeypatch, expiry):
    owner, row, *_ = sample
    snapshot = row["native_snapshot"]
    now = datetime.now(UTC)
    snapshot["recent_context"][0]["published_at"] = (now - timedelta(hours=1)).isoformat()
    if expiry == "observation":
        snapshot["source_checked_at"] = (now - timedelta(minutes=29)).isoformat()
    else:
        snapshot["recent_context"][0]["published_at"] = (
            now - timedelta(days=14) + timedelta(minutes=1)
        ).isoformat()
    owner.store.put(REGISTRY, row["id"], row)
    result = _read(sample, monkeypatch)
    assert result["fresh_confirmed_posts"] == 1
    assert result["catalog_capacity_by_profiles"] == [0, 1, 2, 2]
    assert result["matched_capacity_by_profiles"] == [0, 0, 0, 0]
