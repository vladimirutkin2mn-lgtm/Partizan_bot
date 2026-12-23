"""Full offline discovery -> ranking -> review with a real saved plan and an inert Telegram client."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_telegram_draft_ranking import QUESTION
from test_telegram_draft_ranking import mixed as mixed
from test_telegram_group_review_end_to_end import GROUP_URL

from app.audience_intelligence_service import audience_intelligence_service
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.config import get_settings
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_service import distribution_execution_service
from app.distribution_play_service import distribution_play_service
from app.distribution_schemas import AudienceDistributionMapView
from app.icp_service import icp_service
from app.telegram_client_publishing import customer_telegram_client_publish_service
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_draft_history import (
    group_is_reserved,
    group_review_decision,
    pending_group_review_scopes,
    telegram_group_review_already_handled,
)
from app.telegram_group_draft_scope import find_group_draft_scope, ready_group_replacement_scope
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_sender_formats import REVIEWED_SCOPE, reviewed_eligibility

HANDLE = GROUP_URL.rsplit("/", 1)[1]
STATEMENT = "Такие встречи проходят каждые выходные."
NEXT_STATEMENT = "В новом клубе стало тише, можно познакомиться и спокойно поговорить."


def _refresh(
    m, monkeypatch, text=QUESTION, number=42, *, access="READY", adaptive=False, duplicate=False,
    group_access="READY", refresh_status="VERIFIED", from_cache=False, access_reason=None,
    expected_draftable=0, published_at=None,
):
    project = UUID(m.identity.profile_config["customer_project_id"])
    now = datetime.now(UTC)
    message = {
        "url": f"{GROUP_URL}/{number}", "message_id": number, "text": text,
        "published_at": published_at or (now - timedelta(minutes=3)).isoformat(),
    }
    meta = {**m.group.metadata, "recent_context": [message], "source_checked_at": now.isoformat()}
    group = m.group.model_copy(update={"id": uuid4(), "metadata": meta})
    items = [group]
    if duplicate:
        items.insert(0, group.model_copy(update={
            "id": uuid4(), "icp_id": uuid4(), "metadata": {**meta, "recent_context": []},
        }))
    distribution = AudienceDistributionMapView(
        product_id=m.product.id, product_revision_id=m.product.revision_id, top_icp_count=1,
        opportunity_count=len(items), opportunities=items,
    )
    m.plan(*items)
    calls = []

    async def discover(*_):
        group.metadata["registry_refresh_status"] = refresh_status
        if not from_cache:
            group.metadata["source_checked_at"] = datetime.now(UTC).isoformat()
        TelegramCommunityRegistry(m.store).upsert(
            product_id=m.product.id, canonical_key=group.canonical_key, title=group.title,
            url=GROUP_URL, kind="GROUP", metadata=group.metadata,
        )
        return distribution

    async def rediscover(*_, **__):
        current = audience_intelligence_service.get(m.product.id)
        merged = audience_intelligence_service._merge_opportunities(current.opportunities, [group])
        return current.model_copy(update={"opportunities": merged})

    async def check(pid, url, mode, *, require_latest=False, expected_group_message=None):
        assert pid == project
        if mode == "GROUP_REPLY":
            assert expected_group_message == (meta["telegram_entity_id"], text)
        calls.append((mode, url, require_latest))
        result = TelegramOpportunityPreflightResult(
            status=access if mode == "GROUP_REPLY" else group_access, handle=HANDLE,
            post_id=number if mode == "GROUP_REPLY" else None,
            reason=access_reason,
            action_target_mode=mode,
        )
        memory = TelegramCommunityRestrictionMemory(m.store)
        memory.observe_preflight(project, result, account_key=memory.account_key(project))
        return result

    monkeypatch.setattr(icp_service, "get", lambda product: SimpleNamespace(icps=[]))
    service = AutonomousOpportunityRefreshService(
        store=m.store, telegram_preflight_service=SimpleNamespace(check_target=check),
        audience_service=SimpleNamespace(discover=discover,
                                         update_opportunity=audience_intelligence_service.update_opportunity),
    )
    if adaptive:
        service._audience_service.discover_with_hints = rediscover
        monkeypatch.setattr(service, "_adaptive_discovery_hints", lambda **_: ["one hint"])
    m.store.delete("autonomous_opportunity_refresh", str(m.product.id))
    [result] = asyncio.run(service.run_once(product_id=m.product.id, force=True))
    assert result["status"] == "REFRESHED", result
    assert result["adaptive_discovery_rounds"] == (2 if adaptive else 1)
    assert result["telegram_draftable_target_count"] == expected_draftable
    [row] = result["telegram_target_selection"]["targets"]
    assert row["handle"] == HANDLE
    assert len(calls) == 1, calls
    return row, calls[0]


def _old_preview(m, *, days=17, previous=None, legacy=False):
    group = m.group
    if previous:
        checked = datetime.now(UTC) - timedelta(days=days, minutes=4)
        meta = {
            **group.metadata, "source_checked_at": checked.isoformat(),
            "recent_context": [{
                "url": f"{GROUP_URL}/40", "message_id": 40, "text": previous,
                "published_at": (checked - timedelta(minutes=1)).isoformat(),
            }],
        }
        group = group.model_copy(update={"metadata": meta})
        TelegramCommunityRegistry(m.store).upsert(
            product_id=m.product.id, canonical_key=group.canonical_key, title=group.title,
            url=GROUP_URL, kind="GROUP", metadata=meta,
        )
    m.plan(group)
    assert m.sweep().waiting_approval_count == 1
    [draft] = m.queue()
    assert draft["review_only"] and not draft["review_publish_allowed"]
    key = draft["action_id"]
    updated = distribution_execution_service.update_customer_telegram_draft(
        UUID(key), expected_target_url=GROUP_URL, expected_content_text=draft["content_text"],
        edited_text="An exact customer revision that must survive.",
    )
    saved = updated.model_dump(mode="json")
    saved["prepared_at"] = (datetime.now(UTC) - timedelta(days=days, minutes=2)).isoformat()
    saved["operational_metadata"]["telegram_group_edited_at"] = saved["prepared_at"]
    if legacy:
        # A pre-marker preview still has its original native opportunity.
        for field in ("telegram_draft_entity_id", "telegram_group_message_id",
                      "telegram_group_message_hash", "telegram_group_excerpt_hash"):
            saved["operational_metadata"].pop(field, None)
    m.store.put("distribution_action", key, saved)
    return key, updated.content_text


def test_discovery_picks_one_verified_message_then_replaces_old_preview_only_once(mixed, monkeypatch):
    m = mixed
    key, text = _old_preview(m)
    row, call = _refresh(m, monkeypatch)
    assert call == ("GROUP_REPLY", f"{GROUP_URL}/42", True)
    assert row["reason"] == "GROUP_DRAFT_AVAILABLE"
    assert m.store.get("distribution_action", key)["status"] == "PREPARED"
    assert m.sweep().waiting_approval_count == 1
    archive, current = sorted(m.queue(), key=lambda draft: not draft["review_archived"])
    assert archive["action_id"] == key and archive["content_text"] == text
    assert archive["saved_from_previous_plan"] and archive["review_archived"]
    assert not any(archive[k] for k in (
        "review_queue_eligible", "review_publish_allowed", "review_edit_allowed",
    ))
    assert current["action_type"] == "REPLY" and current["review_preview_only"]
    assert current["target_url"] == f"{GROUP_URL}/42" and not current["review_publish_allowed"]
    assert not m.store.get("distribution_action", key)["operational_metadata"].get("customer_skipped_target")
    row, _ = _refresh(m, monkeypatch)
    assert row["reason"] == "GROUP_DRAFT_PENDING"
    assert not m.sweep().waiting_approval_count
    assert m.composer.await_count == 2


@pytest.mark.parametrize("case", ["reply", "standalone", "unchanged", "edited", "failed", "concurrent"])
def test_newly_eligible_group_replaces_only_proven_stale_unbound_reply(mixed, monkeypatch, case):
    m = mixed
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    _refresh(m, monkeypatch, QUESTION, number=40)
    assert m.sweep().waiting_approval_count == 1
    [preview] = m.queue()
    assert preview["action_type"] == "REPLY" and preview["review_preview_only"]
    key = preview["action_id"]
    old = m.store.get("distribution_action", key)
    old["prepared_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    if case == "edited":
        old["operational_metadata"]["telegram_group_edited_at"] = datetime.now(UTC).isoformat()
    m.store.put("distribution_action", key, old)
    sender = m.identity.model_copy(update={
        "profile_config": {**m.identity.profile_config, "rollout_scope": REVIEWED_SCOPE},
        "eligibility": reviewed_eligibility(),
    })
    distribution_control_plane_service._persist_identity(sender)
    text = "Как выбрать время для первой встречи?"
    if case == "unchanged":
        text = QUESTION
    if case == "standalone":
        text = NEXT_STATEMENT
    row, _ = _refresh(m, monkeypatch, text, number=43)
    assert row["reason"] == "PENDING"
    mode = "STANDALONE_POST" if case == "standalone" else "REPLY"
    [play] = [p for p in distribution_play_service.get(m.product.id).plays
              if p.status == "READY" and p.action_type == mode]
    scope = ready_group_replacement_scope(m.store, m.product.id, play)
    if case in {"edited", "unchanged"}:
        assert row.get("draft_reason") != "REPLACE"
        assert not scope and not m.sweep().waiting_approval_count
        assert m.composer.await_count == 1 and m.store.get("distribution_action", key) == old
        return
    assert scope and scope.identity_id == sender.id
    assert row["draft_reason"] == "REPLACE"
    if case == "failed":
        m.composer.side_effect = ValueError("Synthetic writer failure")
    if case == "concurrent":
        original = m.store.replace_snapshots

        def edit_before_save(changes):
            if any(ns == "distribution_action" and action == key for ns, action, _, _ in changes):
                distribution_execution_service.update_customer_telegram_draft(
                    UUID(key), expected_target_url=preview["target_url"],
                    expected_content_text=preview["content_text"], edited_text="Keep this revision",
                )
            return original(changes)

        monkeypatch.setattr(m.store, "replace_snapshots", edit_before_save)
    outcome = m.sweep()
    assert m.composer.await_count == 2
    if case in {"failed", "concurrent"}:
        assert not outcome.waiting_approval_count
        [remaining] = m.queue()
        assert remaining["action_id"] == key and remaining["action_status"] == "PREPARED"
        assert remaining["content_text"] == (
            "Keep this revision" if case == "concurrent" else preview["content_text"]
        )
        return
    assert outcome.waiting_approval_count == 1
    monkeypatch.setattr(customer_telegram_client_publish_service, "readiness_blocker", lambda: None)
    monkeypatch.setattr(customer_telegram_client_publish_service, "is_connected", lambda _: True)
    archive, current = sorted(m.queue(), key=lambda row: not row["review_archived"])
    assert archive["action_id"] == key and archive["content_text"] == preview["content_text"]
    assert archive["review_archived"] and not archive["review_publish_allowed"]
    assert current["action_type"] == mode and current["action_status"] == "PREPARED"
    assert current["target_url"] == (GROUP_URL if case == "standalone" else f"{GROUP_URL}/43")
    pending = m.store.get("distribution_action", current["action_id"])
    assert pending["operational_metadata"]["telegram_group_review_only"]
    assert pending["distribution_identity_id"] is pending["campaign_slot_id"] is None
    assert current["review_publish_allowed"] and not current["review_preview_only"]
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 2


@pytest.mark.parametrize("case", ["no_change", "new_edit", "not_ready", "failed", "concurrent", "age_only"])
def test_active_draft_survives_until_proven_context_change_and_successful_commit(mixed, monkeypatch, case):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    m = mixed
    key, text = _old_preview(
        m, days=0 if case == "new_edit" else 17, previous=STATEMENT if case == "no_change" else None,
    )
    if case == "age_only":
        m.plan(m.group.model_copy(update={"id": uuid4()}))
    else:
        row, call = _refresh(
            m, monkeypatch, STATEMENT if case == "no_change" else QUESTION,
            access="NO_WRITE_ACCESS" if case == "not_ready" else "READY",
        )
        if case == "no_change":
            assert call == ("STANDALONE_POST", GROUP_URL, False)
            assert row["reason"] == "GROUP_DRAFT_PENDING"
        if case == "not_ready":
            assert row["access"] == "NO_WRITE_ACCESS"
        if case == "new_edit":
            assert row["reason"] == "GROUP_DRAFT_PENDING"
    if case == "failed":
        m.composer.side_effect = ValueError("synthetic writer failure")
    if case == "concurrent":
        original = m.store.replace_snapshots

        def edit_before_save(changes):
            if any(ns == "distribution_action" and action == key for ns, action, _, _ in changes):
                distribution_execution_service.update_customer_telegram_draft(
                    UUID(key), expected_target_url=GROUP_URL, expected_content_text=text,
                    edited_text="Newer edit wins",
                )
            return original(changes)

        monkeypatch.setattr(m.store, "replace_snapshots", edit_before_save)
    assert not m.sweep().waiting_approval_count
    [current] = m.queue()
    assert current["action_id"] == key and current["action_status"] == "PREPARED"
    assert current["content_text"] == ("Newer edit wins" if case == "concurrent" else text)
    assert not current["review_archived"]
    assert m.composer.await_count == (2 if case in {"failed", "concurrent"} else 1)
    assert distribution_play_service.get(m.product.id).plays


@pytest.mark.parametrize("adaptive,duplicate", [(True, False), (False, True), (True, True)])
def test_denied_reply_has_no_standalone_fallback(mixed, monkeypatch, adaptive, duplicate):
    row, call = _refresh(
        mixed, monkeypatch, access="PRECHECK_FAILED", adaptive=adaptive, duplicate=duplicate,
        access_reason="TARGET_NO_LONGER_LATEST",
    )
    assert call == ("GROUP_REPLY", f"{GROUP_URL}/42", True)
    assert row["access"] == "PRECHECK_FAILED"
    assert row["access_failure"] == "TARGET_NO_LONGER_LATEST"
    assert row["format_reason"] == "REPLY_QUESTION" and row["latest_message_id"] == 42
    assert "draft_reason" not in row
    assert not mixed.sweep().waiting_approval_count
    assert not mixed.queue()
    mixed.composer.assert_not_awaited()


def test_group_rename_keeps_pending_draft_reservation_under_both_names(mixed):
    m = mixed
    generation = m.plan(m.group)
    play = next(p for p in generation.plays if p.action_type == "STANDALONE_POST")
    scope = find_group_draft_scope(m.store, m.product.id, play)
    assert scope and scope.peer_id
    assert m.sweep().waiting_approval_count == 1
    renamed = replace(scope, target_url="https://t.me/renamed_review_group/123")
    updated = play.model_copy(update={"id": uuid4(), "opportunity_id": uuid4(), "action_type": "REPLY"})
    assert telegram_group_review_already_handled(m.store, updated, renamed)
    reserved = pending_group_review_scopes(m.store, m.product.id)
    for url in (scope.target_url, renamed.target_url):
        assert group_is_reserved(reserved, scope.project_id, scope.telegram_user_id, url, scope.peer_id)
    assert not group_is_reserved(
        reserved, scope.project_id, scope.telegram_user_id, renamed.target_url, scope.peer_id + 1,
    )


def _standalone_decision(m):
    plan = distribution_play_service.get(m.product.id)
    play = next(p for p in plan.plays if p.action_type == "STANDALONE_POST")
    scope = find_group_draft_scope(m.store, m.product.id, play)
    assert scope
    return group_review_decision(m.store, play, scope)


@pytest.mark.parametrize("legacy", ["current", "archived_peer", "no_message"])
def test_stale_standalone_can_follow_new_group_context_without_a_direct_question(mixed, monkeypatch, legacy):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    m = mixed
    key, text = _old_preview(
        m, previous=None if legacy == "no_message" else STATEMENT, legacy=legacy == "archived_peer",
    )
    row, call = _refresh(m, monkeypatch, NEXT_STATEMENT)
    assert call == ("STANDALONE_POST", GROUP_URL, False)
    assert row["reason"] == "GROUP_DRAFT_AVAILABLE"
    assert row["draft_reason"] == _standalone_decision(m) == "REPLACE"
    assert m.sweep().waiting_approval_count == 1
    archive, current = sorted(m.queue(), key=lambda item: not item["review_archived"])
    assert archive["action_id"] == key and archive["content_text"] == text
    assert not archive["review_edit_allowed"] and not archive["review_publish_allowed"]
    assert current["action_type"] == "STANDALONE_POST" and current["target_url"] == GROUP_URL
    assert current["review_preview_only"] and not current["review_publish_allowed"]
    target = m.composer.await_args.kwargs["target"]
    assert target.url == GROUP_URL and target.group_register_excerpt == NEXT_STATEMENT
    assert m.store.get("distribution_action", current["action_id"])["operational_metadata"][
        "telegram_group_message_id"
    ] == 42
    row, _ = _refresh(m, monkeypatch, "У нас теперь есть и новое удобное место.", number=43)
    assert row["reason"] == "GROUP_DRAFT_PENDING"
    assert row["draft_reason"] == _standalone_decision(m) == "RECENT"
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 2


@pytest.mark.parametrize("previous, latest, expected", [
    (STATEMENT, STATEMENT.upper(), "UNCHANGED"),
    ((STATEMENT + " ") * 8 + "один", (STATEMENT + " ") * 8 + "два", "UNCHANGED"),
    (STATEMENT, "Привет!", "UNSUITABLE_CONTEXT"),
    (STATEMENT, "Приглашаем всех https://example.org", "UNSUITABLE_CONTEXT"),
], ids=["same_text", "same_excerpt", "short", "link"])
def test_refresh_needs_meaningful_new_writer_context(mixed, monkeypatch, previous, latest, expected):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    key, _ = _old_preview(mixed, previous=previous)
    row, _ = _refresh(mixed, monkeypatch, latest)
    assert row["reason"] == "GROUP_DRAFT_PENDING"
    assert row["draft_reason"] == _standalone_decision(mixed) == expected
    assert not mixed.sweep().waiting_approval_count
    [current] = mixed.queue()
    assert current["action_id"] == key and mixed.composer.await_count == 1


@pytest.mark.parametrize("previous", ["legacy_standalone", "reply"])
def test_fresh_noise_keeps_old_preview_until_a_useful_message_arrives(mixed, monkeypatch, previous):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    m = mixed
    if previous == "legacy_standalone":
        key, _ = _old_preview(m, days=20, previous=STATEMENT, legacy=True)
        old = m.store.get("distribution_action", key)
    else:
        _refresh(m, monkeypatch, QUESTION, number=40)
        assert m.sweep().waiting_approval_count == 1
        [reply] = m.queue()
        assert reply["action_type"] == "REPLY"
        key = reply["action_id"]
        old = m.store.get("distribution_action", key)
        old["prepared_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        m.store.put("distribution_action", key, old)

    row, _ = _refresh(m, monkeypatch, "Переходите по ссылке https://example.org")
    assert row["mode"] == "STANDALONE_POST" and row["format_reason"] == "UNSUITABLE"
    assert row["draft_reason"] == _standalone_decision(m) == "UNSUITABLE_CONTEXT"
    assert row["reason"] == "GROUP_DRAFT_PENDING"
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 1
    assert m.store.get("distribution_action", key) == old

    row, _ = _refresh(m, monkeypatch, NEXT_STATEMENT, number=43)
    assert row["draft_reason"] == _standalone_decision(m) == "REPLACE"
    assert m.sweep().waiting_approval_count == 1
    archive, current = sorted(m.queue(), key=lambda item: not item["review_archived"])
    assert archive["review_archived"] and archive["action_id"] == key
    assert archive["content_text"] == old["content_text"]
    assert current["action_type"] == "STANDALONE_POST" and current["review_preview_only"]
    assert not current["review_publish_allowed"]
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 2


@pytest.mark.parametrize("blocker", [
    "access", "recent_edit", "peer", "locked", "mismatched_evidence", "writer_rollback",
])
def test_standalone_refresh_protects_unverified_targets_and_recent_edits(mixed, monkeypatch, blocker):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    m = mixed
    key, text = _old_preview(m, previous=STATEMENT)
    if blocker == "writer_rollback":
        monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", False)
    old = m.store.get("distribution_action", key)
    meta = old["operational_metadata"]
    if blocker == "peer":
        meta["telegram_draft_entity_id"] += 1
    if blocker == "locked":
        meta["customer_exact_content_locked"] = True
    if blocker == "recent_edit":
        meta["telegram_group_edited_at"] = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    m.store.put("distribution_action", key, old)
    row, _ = _refresh(
        m, monkeypatch, NEXT_STATEMENT, group_access="NO_WRITE_ACCESS" if blocker == "access" else "READY",
    )
    if blocker == "access":
        assert row["access"] == "NO_WRITE_ACCESS"
    elif blocker == "mismatched_evidence":
        # A newer registry snapshot appeared after ranking.
        changed = {**m.group.metadata, "recent_context": [{
            "url": f"{GROUP_URL}/42", "message_id": 42, "text": "Edited message in this same group.",
            "published_at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
        }], "source_checked_at": datetime.now(UTC).isoformat()}
        TelegramCommunityRegistry(m.store).upsert(
            product_id=m.product.id, canonical_key=m.group.canonical_key, title=m.group.title,
            url=GROUP_URL, kind="GROUP", metadata=changed,
        )
        assert _standalone_decision(m) == "NO_FRESH_CONTEXT"
    else:
        assert row["reason"] == "GROUP_DRAFT_PENDING"
        expected = "RECENT" if blocker == "recent_edit" else "PROTECTED"
        assert row["draft_reason"] == _standalone_decision(m) == expected
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 1
    saved = m.store.get("distribution_action", key)
    assert saved["status"] == "PREPARED" and saved["content_text"] == text


def test_group_context_changed_in_flight_preserves_original_draft(mixed, monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    m = mixed
    key, text = _old_preview(m, previous=STATEMENT)
    _refresh(m, monkeypatch, NEXT_STATEMENT)
    compose = m.composer.side_effect

    async def mutate_context(**kwargs):
        # Both stores agree on an edit to the same message ID, but the writer saw the old text.
        mapping = m.store.get("audience_distribution_map", str(m.product.id))
        [group] = mapping["opportunities"]
        group["metadata"]["recent_context"][0]["text"] = "Someone has edited the latest message."
        group["metadata"]["source_checked_at"] = group["metadata"]["publisher_participation_preflight"][
            "checked_at"
        ]
        m.store.put("audience_distribution_map", str(m.product.id), mapping)
        TelegramCommunityRegistry(m.store).upsert(
            product_id=m.product.id, canonical_key=m.group.canonical_key, title=m.group.title,
            url=GROUP_URL, kind="GROUP", metadata=group["metadata"],
        )
        assert _standalone_decision(m) == "REPLACE"
        return await compose(**kwargs)

    m.composer.side_effect = mutate_context
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 2
    [draft] = m.queue()
    assert draft["action_id"] == key and draft["content_text"] == text and not draft["review_archived"]


@pytest.mark.parametrize("status, cached, expected", [
    ("DEFERRED", False, "REPLACE"),
    ("DEFERRED", True, "NO_FRESH_CONTEXT"),
    ("VERIFIED", True, "NO_FRESH_CONTEXT"),
    ("RETRYABLE_FAILED", False, "NO_FRESH_CONTEXT"),
    ("DEFERRED_FLOOD_WAIT", False, "NO_FRESH_CONTEXT"),
    ("INSPECTION_UNAVAILABLE", False, "NO_FRESH_CONTEXT"),
])
def test_refresh_needs_native_observation_in_same_search(mixed, monkeypatch, status, cached, expected):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    _old_preview(mixed, previous=STATEMENT)
    row, _ = _refresh(mixed, monkeypatch, NEXT_STATEMENT, refresh_status=status, from_cache=cached)
    assert row["draft_reason"] == _standalone_decision(mixed) == expected
    assert mixed.sweep().waiting_approval_count == int(expected == "REPLACE")
