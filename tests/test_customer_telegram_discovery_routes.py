"""Owner-only API coverage for read-only customer Telegram discovery progress."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.autonomous_opportunity_refresh import AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE
from app.customer_account import customer_account_service
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.growth_balance import growth_balance_service
from app.main import app
from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
from app.telegram_discovery_stage_queue import (
    TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE,
    TELEGRAM_DISCOVERY_RETENTION_NAMESPACE,
    TELEGRAM_DISCOVERY_STAGE_NAMESPACE,
    TelegramDiscoveryStageQueue,
)


@pytest.fixture(autouse=True)
def reset_state() -> None:
    customer_account_service.reset()
    customer_funnel_service.reset()
    growth_balance_service.reset()
    store = get_runtime_store()
    for namespace in (
        AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
        TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE,
        TELEGRAM_DISCOVERY_RETENTION_NAMESPACE,
        TELEGRAM_DISCOVERY_STAGE_NAMESPACE,
    ):
        store.clear_namespace(namespace)


def _register(client: TestClient, email: str):
    preview = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="A clearly defined niche product and audience.",
            website_url="https://example.com",
            market="United States",
            goal="Find qualified customers",
            budget_usd=200,
        )
    )
    result = client.post(
        "/customer/account/register",
        json={
            "email": email,
            "password": "correct-horse-42",
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        },
    )
    assert result.status_code == 200
    return preview


def _product_for(project_id):
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    product_id = uuid4()
    project["product_id"] = str(product_id)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), project)
    return product_id


def test_owner_only_read_and_no_cross_account_stage_data():
    owner, intruder = TestClient(app), TestClient(app)
    project = _register(owner, "diag-owner@example.com")
    other = _register(intruder, "diag-other@example.com")
    product = _product_for(project.project_id)
    _product_for(other.project_id)
    queue = TelegramDiscoveryStageQueue(get_runtime_store(), product, run_id="private-run")
    queue.start()
    queue.mark(
        "registry", "SKIPPED_NO_CANDIDATES", reason="EMPTY_REGISTRY",
        source="REGISTRY_NATIVE_REFRESH",
    )
    queue.mark(
        "native", "NO_FIT", reason="NO_FIT_MATCH",
        source="TELETHON_NATIVE", query="FemDom discussion groups",
        query_language="en", language_coverage={"ru": 3, "en": 0},
        candidate_count=2,
    )
    queue.mark(
        "catalog", "SKIPPED_DISABLED", reason="DISABLED",
        source="TGSTAT_PUBLIC",
    )
    queue.mark(
        "paid", "BLOCKED", reason="NATIVE_SEARCH_NOT_COMPLETED",
        source="OPENAI_WEB", query="site:t.me FemDom",
    )
    now = datetime.now(UTC)
    next_check = (now + timedelta(hours=24)).isoformat()
    get_runtime_store().put(
        AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
        str(product),
        {
            "status": "REFRESHED", "next_attempt_at": next_check,
            "next_attempt_reason": "NORMAL_DISCOVERY_INTERVAL",
            "attempted_at": (now - timedelta(minutes=5)).isoformat(),
            "last_success_at": now.isoformat(),
            "telegram_preflight_checked": 7,
            "telegram_preflight_ready": 2,
            "telegram_preflight_join_required": 3,
            "telegram_preflight_excluded": 2,
            "play_count": 8, "ready_play_count": 2,
        },
    )

    url = f"/customer/workspace/{project.project_id}/telegram-discovery"
    response = owner.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "COMPLETED"
    assert data["last_run_complete"] is True
    assert datetime.fromisoformat(data["next_refresh_at"].replace("Z", "+00:00")) == (
        datetime.fromisoformat(next_check)
    )
    assert len(data["stages"]) == 4
    by_stage = {item["stage"]: item for item in data["stages"]}
    assert by_stage["native"]["source"] == "Telegram"
    assert by_stage["native"]["search_query"] == "FemDom discussion groups"
    assert by_stage["native"]["query_language"] == "en"
    assert by_stage["native"]["language_coverage"] == {"ru": 3, "en": 0}
    assert by_stage["native"]["candidate_count"] == 2
    assert by_stage["paid"]["status"] == "BLOCKED"
    assert data["latest_search"]["access"] == {
        "checked": 7, "ready": 2, "join_required": 3, "excluded": 2,
        "blocked": None, "check_failed": None, "other": None,
    }
    assert data["latest_search"]["drafts_prepared"] is None
    assert data["latest_search"]["target_selection"] is None  # Legacy search without target evidence.
    assert "billing" not in str(data).casefold()
    assert "session" not in str(data).casefold()
    assert "publisher" not in str(data).casefold()
    assert "private-run" not in str(data)

    selection = {
        "total": 1, "partial": False, "targets": [
            {"handle": "publicgroup", "mode": "STANDALONE_POST", "access": "READY",
             "reason": "PENDING", "duplicates": 2},
        ],
    }
    record = get_runtime_store().get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product))
    record.update(
        product_id=str(product), telegram_preflight_project_id=str(project.project_id),
        telegram_draftable_target_count=0, telegram_target_selection=selection,
        telegram_channel_window={
            "since": (now - timedelta(hours=5)).isoformat(),
            "channels": {"a" * 64: (now - timedelta(hours=4)).isoformat()},
        },
        telegram_preflight_checked=1, telegram_preflight_ready=1,
        telegram_preflight_join_required=0, telegram_preflight_excluded=0,
    )
    get_runtime_store().put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product), record)
    last = owner.get(url).json()["latest_search"]
    assert last["target_selection"] == selection
    assert last["new_comment_channels"]["count"] == 1
    assert "a" * 64 not in str(last)
    assert TestClient(app).get(url).status_code == 401
    assert intruder.get(url).status_code == 403
    own = intruder.get(f"/customer/workspace/{other.project_id}/telegram-discovery")
    assert own.json()["latest_search"] is None
    for overrides in (
        {"product_id": str(uuid4())}, {"telegram_preflight_project_id": str(uuid4())},
        {"telegram_draftable_target_count": 1}, {"telegram_target_selection": {
            **selection, "targets": [{**selection["targets"][0], "handle": "https://t.me/+private"}],
        }},
    ):
        get_runtime_store().put(
            AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product), {**record, **overrides},
        )
        last = owner.get(url).json()["latest_search"]
        assert last["target_selection"] is None
        assert "new_comment_channels" not in last


def test_search_languages_redact_invalid_saved_data_and_keep_old_results_unknown():
    service = CustomerTelegramDiscoveryService(MemoryRuntimeStateStore())
    stages = service._public_stages({"stages": [
        {"stage": "native", "status": "COMPLETED", "query": "book club"},
        {"stage": "native", "status": "COMPLETED", "query_language": "en",
         "language_coverage": {"en": -1, "ru": False, "raw": "unknown"}},
        {"stage": "paid", "status": "BLOCKED", "query_language": "ru", "query": "книги"},
        {"stage": "native", "status": "NO_FIT", "query": "book club",
         "query_language": ["en"], "language_coverage": {"ru": "4", "en": 0}},
    ]})
    assert all(item.query_language is None for item in stages)
    assert [item.language_coverage for item in stages] == [None, None, None, {"en": 0}]


def test_no_run_and_unmapped_project_are_graceful_not_fake_success():
    client = TestClient(app)
    project = _register(client, "diag-empty@example.com")
    url = f"/customer/workspace/{project.project_id}/telegram-discovery"
    before = client.get(url)
    assert before.status_code == 200
    assert before.json()["status"] == "NOT_RUN"
    assert before.json()["stages"] == []
    product = _product_for(project.project_id)
    after = client.get(url)
    assert after.status_code == 200
    assert after.json()["status"] == "NOT_RUN"
    assert after.json()["stages"] == []
    # Ensure a normal request does not schedule discovery or reserve paid spend.
    assert get_runtime_store().get(TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE, str(product)) is None


def test_partial_run_has_pending_stages_and_unknown_reason_is_redacted():
    client = TestClient(app)
    project = _register(client, "diag-partial@example.com")
    product = _product_for(project.project_id)
    queue = TelegramDiscoveryStageQueue(get_runtime_store(), product)
    queue.start()
    queue.mark(
        "native", "FAILED_RETRYABLE",
        reason="Internal URL https://secret.example/private?token=abc",
        error_type="SecretProviderError",
        query="<script>alert(1)</script>",
        source="TELETHON_NATIVE",
    )
    result = client.get(
        f"/customer/workspace/{project.project_id}/telegram-discovery"
    )
    assert result.status_code == 200
    data = result.json()
    assert data["status"] == "IN_PROGRESS"
    native = next(item for item in data["stages"] if item["stage"] == "native")
    assert native["detail"] == "Research encountered a temporary error"
    assert "secret.example" not in str(data)
    assert "SecretProviderError" not in str(data)
    assert native["search_query"] == "<script>alert(1)</script>"
    assert any(item["status"] == "PENDING" for item in data["stages"])
    assert data["latest_search"] is None


def test_last_completed_search_is_distinct_from_a_new_attempt_and_source_diagnostics():
    store = MemoryRuntimeStateStore()
    project_id, product_id = uuid4(), uuid4()
    now = datetime.now(UTC)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), {
        "id": str(project_id), "product_id": str(product_id),
    })
    completed = {
        "attempted_at": (now - timedelta(hours=7)).isoformat(),
        "last_success_at": (now - timedelta(hours=6)).isoformat(),
        "telegram_preflight_project_id": str(project_id),
        "telegram_preflight_checked": 4,
        "telegram_preflight_ready": 1,
        "telegram_preflight_join_required": 1,
        "telegram_preflight_excluded": 2,
        "telegram_preflight_blocked": 1,
        "telegram_preflight_check_failed": 1,
        "telegram_preflight_other": 0,
    }
    refresh = {
        "status": "FAILED",
        "attempted_at": (now - timedelta(minutes=2)).isoformat(),
        "updated_at": (now - timedelta(minutes=1)).isoformat(),
        "last_success_at": completed["last_success_at"],
        "last_completed_search": completed,
    }
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id), refresh)
    service = CustomerTelegramDiscoveryService(store)
    # The latest completed refresh does not depend on retained source rows.
    before_new_source_run = service.for_project(project_id, now=now)
    assert before_new_source_run.stages == []
    assert before_new_source_run.latest_search.access.model_dump() == {
        "checked": 4, "ready": 1, "join_required": 1, "excluded": 2,
        "blocked": 1, "check_failed": 1, "other": 0,
    }
    assert before_new_source_run.latest_search.completed_at == now - timedelta(hours=6)
    assert before_new_source_run.activity.attempt_state == "FAILED"
    TelegramDiscoveryStageQueue(store, product_id, now=now).start()
    next_source_run = service.for_project(project_id, now=now)
    assert next_source_run.status == "IN_PROGRESS"
    assert next_source_run.latest_search == before_new_source_run.latest_search


@pytest.mark.parametrize("overrides", [
    {"telegram_preflight_ready": "1"},
    {"telegram_preflight_ready": True},
    {"telegram_preflight_ready": 2},
    {"telegram_preflight_project_id": "different project"},
    {"adaptive_stop_reason": "NO_PUBLISHER_PROJECT"},
])
def test_completed_search_does_not_make_up_missing_unscoped_or_invalid_access_totals(overrides):
    store = MemoryRuntimeStateStore()
    project_id, product_id = uuid4(), uuid4()
    now = datetime.now(UTC)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), {
        "id": str(project_id), "product_id": str(product_id),
    })
    stored = {
        "status": "REFRESHED",
        "attempted_at": (now - timedelta(minutes=1)).isoformat(),
        "last_success_at": now.isoformat(),
        "telegram_preflight_checked": 1,
        "telegram_preflight_ready": 1,
        "telegram_preflight_join_required": 0,
        "telegram_preflight_excluded": 0,
    }
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id), {**stored, **overrides})
    outcome = CustomerTelegramDiscoveryService(store).for_project(project_id, now=now).latest_search
    assert outcome.completed_at == now
    assert outcome.access is None
    assert outcome.drafts_prepared is None


def test_saved_community_endpoint_uses_registry_and_checks_owner_before_reading():
    from app.telegram_community_registry import (
        TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
        TelegramCommunityRegistry,
    )

    owner, intruder = TestClient(app), TestClient(app)
    project = _register(owner, 'community-owner@example.com')
    _register(intruder, 'community-intruder@example.com')
    product = _product_for(project.project_id)
    store = get_runtime_store()
    registry = TelegramCommunityRegistry(store)
    registry.upsert(
        product_id=product, canonical_key='telegram:example:community',
        title='Saved community', url='https://t.me/example', kind='CHANNEL',
        metadata={'handle': 'example', 'community_fit_pass': True,
                  'audience_decision': 'CONFIRMED', 'native_research_status': 'VERIFIED',
                  'source_checked_at': datetime.now(UTC).isoformat(),
                  'action_target_url': 'https://t.me/example/2148'},
    )
    before = store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
    url = f'/customer/workspace/{project.project_id}/telegram-communities'
    assert TestClient(app).get(url).status_code == 401
    assert intruder.get(url).status_code == 403
    response = owner.get(url)
    assert response.status_code == 200
    [item] = response.json()
    assert item['last_post_url'] == 'https://t.me/example/2148'
    assert item['audience_decision'] == 'CONFIRMED'
    assert item['snapshot_state'] == 'CHECKED'
    assert owner.post(url).status_code == 405
    assert store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE) == before
    assert store.get(TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE, str(product)) is None


def test_activity_projection_is_owner_scoped_read_only_and_pause_overrides_an_old_schedule(request):
    owner, intruder = TestClient(app), TestClient(app)
    preview = _register(owner, "activity-owner@example.com")
    _register(intruder, "activity-intruder@example.com")
    product = _product_for(preview.project_id)
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    project.update(channel_preferences={"TELEGRAM": "AUTO"},
                   channel_publisher_modes={"TELEGRAM": "CLIENT_OWNED"})
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)
    store.put("growth_mandate", str(product), {"status": "PAUSED", "allowed_platforms": ["TELEGRAM"]})
    # This projection-only stub is not a runnable mandate for subsequent sweep tests.
    request.addfinalizer(lambda: store.delete("growth_mandate", str(product)))
    store.put("customer_telegram_connection", str(preview.project_id), {
        "status": "ACTIVE", "secret_reference": "PRIVATE_SESSION",
    })
    store.put("customer_telegram_automation_authorization", str(preview.project_id), {"status": "ENABLED"})
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product), {
        "status": "REFRESHED", "last_success_at": (datetime.now(UTC) - timedelta(hours=6)).isoformat(),
        "next_attempt_at": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
    })
    namespaces = ["growth_mandate", "customer_telegram_connection",
                  "customer_telegram_automation_authorization", AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE]
    before = {key: store.list_namespace(key) for key in namespaces}
    url = f"/customer/workspace/{preview.project_id}/telegram-discovery"
    assert TestClient(app).get(url).status_code == 401
    assert intruder.get(url).status_code == 403
    response = owner.get(url)
    assert response.status_code == 200
    activity = response.json()["activity"]
    assert activity["state"] == "PAUSED"
    assert activity["next_at"] is None
    assert activity["last_success_at"]
    assert activity["publication_permission"] == "ENABLED"
    assert "PRIVATE" not in response.text
    assert {key: store.list_namespace(key) for key in namespaces} == before
    assert store.get(TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE, str(product)) is None


def test_remove_join_permission_is_owner_only_and_cannot_grant_other_scopes(request):
    owner, other = TestClient(app), TestClient(app)
    preview = _register(owner, 'joins-owner@example.com')
    _register(other, 'joins-other@example.com')
    store = get_runtime_store()
    key = 'customer_telegram_automation_authorization', str(preview.project_id)
    grant = {
        'project_id': str(preview.project_id), 'status': 'PAUSED',
        'max_publishes_per_day': 2, 'allow_community_joins': True,
    }
    store.put(*key, grant)
    request.addfinalizer(lambda: store.delete(*key))
    url = f'/customer/workspace/{preview.project_id}/telegram/automation/joins'
    assert TestClient(app).delete(url).status_code == 401
    assert other.delete(url).status_code == 403
    assert store.get(*key) == grant
    result = owner.delete(url)
    assert result.status_code == 200
    assert not result.json()['allow_community_joins']
    assert store.get(*key) == {**grant, 'allow_community_joins': False}


def test_similar_channel_check_keeps_last_phrase_and_does_not_report_new_targets():
    owner = TestClient(app)
    project = _register(owner, "similar-check@example.com")
    product = _product_for(project.project_id)
    store = get_runtime_store()
    url = f"/customer/workspace/{project.project_id}/telegram-discovery"
    now = datetime.now(UTC)
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product), {
        "status": "REFRESHED", "product_id": str(product),
        "attempted_at": (now - timedelta(minutes=5)).isoformat(), "last_success_at": now.isoformat(),
        "telegram_preflight_project_id": str(project.project_id),
        "telegram_preflight_checked": 0, "telegram_preflight_ready": 0,
        "telegram_preflight_join_required": 0, "telegram_preflight_excluded": 0,
    })
    TelegramDiscoveryStageQueue(store, product).mark(
        "native", "NO_FIT", reason="NO_FIT_MATCH", source="TELETHON_NATIVE", query="book clubs",
    )
    check = TelegramDiscoveryStageQueue(store, product)
    check.mark(
        "native", "STAGED_UNVERIFIED", reason="SIMILAR_CHANNELS_STAGED", candidate_count=3,
        source="TELEGRAM_SIMILAR", query="@private_seed", query_language="en",
        inspection={"recommendation_requested": True, "seed": "@private_seed"},
    )
    check.mark("catalog", "SKIPPED_OTHER_SOURCE", reason="SIMILAR_CHANNELS_STAGED", source="TGSTAT_PUBLIC")
    assert "@private_seed" not in str(check.snapshot())
    view = owner.get(url).json()
    assert view["stages"][2]["detail"] == view["stages"][1]["detail"]
    TelegramDiscoveryStageQueue(store, product).mark(
        "native", "DEFERRED_COOLDOWN", reason="NATIVE_QUERY_ALREADY_ATTEMPTED", source="TELETHON_NATIVE",
    )
    before = store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE)
    view = owner.get(url).json()
    assert view["last_telegram_query"]["stages"][0]["search_query"] == "book clubs"
    assert "recommendation_requested" not in view["stages"][1]
    [stage] = view["last_similar_channels"]["stages"]
    assert stage["label"] == "Similar Telegram channels"
    assert stage["recommendation_requested"] is True
    assert stage["candidate_count"] == 3 and "candidate_handles" not in stage
    assert stage["search_query"] is stage["query_language"] is stage["inspected_count"] is None
    assert view["latest_search"]["draftable_targets"] is None
    assert "@private_seed" not in str(view)
    assert store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE) == before


@pytest.mark.parametrize(("status", "reason", "requested"), [
    ("COMPLETED", "SIMILAR_SEED_UNAVAILABLE", False),
    ("COMPLETED", "SIMILAR_CHANNELS_EMPTY", True),
    ("DEFERRED_RATE_LIMIT", "TELEGRAM_FLOOD_WAIT", False),
    ("FAILED_RETRYABLE", "RETRYABLE_FAILED", True),
])
def test_similar_channel_request_evidence_is_explicit_and_source_scoped(status, reason, requested):
    store = MemoryRuntimeStateStore()
    queue = TelegramDiscoveryStageQueue(store, uuid4())
    row = queue.mark("native", status, reason=reason, source="TELEGRAM_SIMILAR",
                     inspection={"recommendation_requested": requested})
    service = CustomerTelegramDiscoveryService(store)
    [public] = service._public_stages({"stages": [{**row, "query": "@private_seed"}]})
    assert public.recommendation_requested is requested and public.search_query is None
    assert "recommendation_requested" not in queue.mark(
        "native", status, reason=reason, source="TELEGRAM_SIMILAR",
        inspection={"recommendation_requested": 1},
    )
    assert "recommendation_requested" not in queue.mark(
        "native", status, reason=reason, source="TELETHON_NATIVE",
        inspection={"recommendation_requested": True},
    )


def test_owner_keeps_searxng_attempt_through_cooldown_without_disclosing_input_or_changing_counts():
    owner = TestClient(app)
    project = _register(owner, "web-search@example.com")
    product = _product_for(project.project_id)
    store = get_runtime_store()
    url = f"/customer/workspace/{project.project_id}/telegram-discovery"
    check = TelegramDiscoveryStageQueue(store, product, supplemental=True)
    check.mark("registry", "SKIPPED_OTHER_SOURCE", reason="PERIODIC_PROSPECTING")
    check.record_searxng({
        "attempted": True, "status": "STAGED_UNVERIFIED", "engine": "bing", "surface": "GROUP",
        "language": "ru", "found_count": 7, "staged_count": 2,
        "query": "sensitive_value", "response": "sensitive_value", "headers": "sensitive_value",
    })
    check.mark("paid", "NOT_APPLICABLE", reason="PERIODIC_PROSPECTING")
    assert "sensitive_value" not in str(check.snapshot())
    second = TelegramDiscoveryStageQueue(store, product, supplemental=True)
    second.record_searxng({"attempted": False, "status": "NO_QUERY", "staged_count": 0})
    second.mark("paid", "NOT_APPLICABLE", reason="PERIODIC_PROSPECTING")
    assert TelegramDiscoveryStageQueue.latest(store, product, supplemental=True)["run_id"] == check.run_id

    current = TelegramDiscoveryStageQueue(store, product)
    current.mark("registry", "COMPLETED", reason="PEER_INSPECTION_COMPLETED", candidate_count=12)
    due = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    current.record_searxng({"attempted": False, "status": "NOT_DUE", "next_attempt_at": due})
    current.mark("paid", "BLOCKED", reason="SEARXNG_NOT_COMPLETED")
    before = store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE)
    payload = owner.get(url).json()
    assert len(payload["stages"]) == 4 and payload["last_telegram_query"] is None
    registry, native, catalog, paid = payload["stages"]
    assert registry["candidate_count"] == 12 and not registry["searxng"]["attempted"]
    assert registry["searxng"]["next_attempt_at"] == due
    assert "staged_count" not in registry["searxng"]
    assert all("searxng" not in row for row in (native, catalog, paid))
    assert "free web search" in paid["detail"]
    history = payload["last_searxng"]
    assert history == payload["additional_community_search"]["stages"][0]["searxng"]
    assert history["found_count"] == 7 and history["staged_count"] == 2 and history["engine"] == "bing"
    assert "sensitive_value" not in str(payload)
    assert store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE) == before

    store.put(CUSTOMER_PROJECT_NAMESPACE, "other", {"id": "other", "product_id": str(product)})
    assert "searxng" not in str(owner.get(url).json())


@pytest.mark.parametrize("status", [
    "BLOCKED", "RATE_LIMITED", "TIMEOUT", "UNAVAILABLE", "ENGINE_UNAVAILABLE",
    "INVALID_RESPONSE", "RESPONSE_TOO_LARGE", "STALE_SCOPE",
])
def test_web_search_error_never_becomes_empty_results(status):
    store, product = MemoryRuntimeStateStore(), uuid4()
    queue = TelegramDiscoveryStageQueue(store, product)
    queue.record_searxng({
        "attempted": True, "status": status, "engine": "duckduckgo", "language": "en", "surface": "CHANNEL",
        "staged_count": 0, "found_count": 0, "query": "private term",
    })
    evidence = queue.snapshot()["stages"][0]["searxng"]
    assert evidence["status"] == status and evidence["attempted"]
    assert "found_count" not in evidence and "staged_count" not in evidence and "query" not in evidence
    assert TelegramDiscoveryStageQueue.last_searxng(store, uuid4(), datetime.now(UTC)) is None


@pytest.mark.parametrize("changes", [
    {"attempted": 1}, {"attempted": False}, {"engine": "private"}, {"language": "private"},
    {"surface": "secret"}, {"next_attempt_at": "secret"}, {"status": "unknown"},
    {"staged_count": 4}, {"found_count": 21}, {"staged_count": True}, {"found_count": 0},
    {"status": "NO_PUBLIC_LINKS"}, {"status": "NO_NEW_COMMUNITIES"},
])
def test_malformed_searxng_diagnostics_never_recorded(changes):
    store, product = MemoryRuntimeStateStore(), uuid4()
    queue = TelegramDiscoveryStageQueue(store, product)
    queue.mark("registry", "COMPLETED", reason="PEER_INSPECTION_COMPLETED")
    queue.record_searxng({
        "attempted": True, "status": "STAGED_UNVERIFIED", "engine": "duckduckgo", "language": "en",
        "surface": "CHANNEL", "found_count": 7, "staged_count": 1, **changes,
    })
    assert "searxng" not in queue.snapshot()["stages"][0]


def test_owner_sees_latest_worker_attempt_and_reserve_without_credentials_or_raw_results():
    owner = TestClient(app)
    project = _register(owner, "web-reserve@example.com")
    product = _product_for(project.project_id)
    store = get_runtime_store()
    url = f"/customer/workspace/{project.project_id}/telegram-discovery"
    now = datetime.now(UTC)
    response = {
        "attempted": True, "engine": "bing", "surface": "CHANNEL", "language": "ru",
        "query_kind": "POSTS", "status": "RESERVED", "found_count": 16, "reserved_count": 12,
        "reserve_size": 20, "recorded_at": (now - timedelta(minutes=10)).isoformat(),
    }
    good = {"attempts": 3, "completed": 2, "errors": 1, "reserved": 22, "released": 4}
    since = (now - timedelta(hours=8)).isoformat()
    state = {
        "project_id": str(project.project_id), "reserve_size": 18, "stats_since": since,
        "reserve": ["private_value"], "last_result": {**response, "query": "private_value"},
        "stats": {
            "POSTS": {**good, "term": "private_value"}, "CHANNEL": {**good, "attempts": 1},
            "WEB": {**good, "errors": True}, "GROUP": {**good, "released": 30},
            "RELATED": {**good, "reserved": 41}, "private_value": good,
        },
    }
    for other in (None, str(uuid4())):
        store.put("telegram_searxng_discovery", str(product), {**state, "project_id": other})
        assert "searxng" not in str(owner.get(url).json())
    store.put("telegram_searxng_discovery", str(product), state)
    payload = owner.get(url).json()
    assert payload["last_searxng"] == response
    assert payload["searxng_summary"] == {"reserve_size": 18, "stats_since": since, "stats": {"POSTS": good}}
    assert payload["stages"] == [] and payload["latest_search"] is None
    assert "private_value" not in str(payload)
    assert store.get("telegram_searxng_discovery", str(product)) == state

    queue = TelegramDiscoveryStageQueue(store, product)
    queue.record_searxng({"attempted": False, "status": "RELEASED", "staged_count": 2, "reserve_size": 18})
    payload = owner.get(url).json()
    assert payload["last_searxng"] == response
    released = payload["stages"][0]["searxng"]
    assert not released["attempted"] and released["staged_count"] == 2 and "found_count" not in released

    queue.record_searxng({**response, "recorded_at": datetime.now(UTC).isoformat(), "query_kind": "WEB"})
    assert owner.get(url).json()["last_searxng"]["query_kind"] == "WEB"
    store.put(CUSTOMER_PROJECT_NAMESPACE, "other", {"id": "other", "product_id": str(product)})
    assert "searxng" not in str(owner.get(url).json())


@pytest.mark.parametrize("status", ["ENGINE_BLOCKED", "ENGINE_RATE_LIMITED", "ENGINE_UNAVAILABLE"])
def test_searxng_engine_pause_is_distinct_from_project_schedule(status):
    queue = TelegramDiscoveryStageQueue(MemoryRuntimeStateStore(), uuid4())
    now = datetime.now(UTC)
    retry, due = (now + timedelta(days=2)).isoformat(), (now + timedelta(hours=2)).isoformat()
    queue.record_searxng({
        "attempted": True, "engine": "duckduckgo", "language": "en", "surface": "GROUP",
        "query_kind": "RELATED", "status": status, "engine_retry_at": retry, "next_attempt_at": due,
        "reserved_count": 0, "found_count": 0, "error": "private",
    })
    info = queue.snapshot()["stages"][0]["searxng"]
    assert info["engine_retry_at"] == retry and info["next_attempt_at"] == due
    assert "found_count" not in info and "reserved_count" not in info and "private" not in str(info)


@pytest.mark.parametrize("status", ["WRONG_TURN", "RESERVE_FULL", "SUFFICIENT"])
def test_skipped_worker_checks_do_not_imply_an_attempt(status):
    queue = TelegramDiscoveryStageQueue(MemoryRuntimeStateStore(), uuid4())
    queue.record_searxng({"attempted": False, "status": status, "staged_count": 0, "reserved_count": 1})
    info = queue.snapshot()["stages"][0]["searxng"]
    assert info["status"] == status and set(info) == {"status", "attempted", "recorded_at"}


@pytest.mark.parametrize("bad", [
    {"query_kind": "private"}, {"reserved_count": 5}, {"reserved_count": True}, {"reserve_size": 51},
    {"reserve_size": 2}, {"status": "RELEASED", "attempted": False, "staged_count": 0},
    {"status": "NO_PUBLIC_LINKS"}, {"status": "NO_NEW_COMMUNITIES"}, {"status": "STAGED_UNVERIFIED"},
])
def test_invalid_reserve_records_are_omitted(bad):
    queue = TelegramDiscoveryStageQueue(MemoryRuntimeStateStore(), uuid4())
    queue.start()
    queue.record_searxng({
        "attempted": True, "engine": "bing", "language": "ru", "surface": "GROUP", "query_kind": "GROUP",
        "status": "RESERVED", "found_count": 4, "reserved_count": 3, "reserve_size": 16, **bad,
    })
    assert "searxng" not in queue.snapshot()["stages"][0]


def test_searxng_background_transfer_is_distinct_from_missing_or_future_attempts():
    store, project, product = MemoryRuntimeStateStore(), uuid4(), uuid4()
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), {"id": str(project), "product_id": str(product)})
    now = datetime.now(UTC)
    future = (now + timedelta(minutes=15)).isoformat()
    transfer = {
        "attempted": False, "status": "RELEASED", "recorded_at": now.isoformat(),
        "staged_count": 3, "reserve_size": 0,
    }
    store.put("telegram_searxng_discovery", str(product), {
        "project_id": str(project), "stats_since": future, "reserve_size": True,
        "stats": {"WEB": {"attempts": 2, "completed": 2, "errors": 0, "reserved": 3, "released": 3}},
        "last_result": {
            "attempted": True, "status": "NO_PUBLIC_LINKS", "language": "ru", "surface": "CHANNEL",
            "query_kind": "WEB", "engine": "bing", "found_count": 0, "reserved_count": 0,
            "reserve_size": 0, "recorded_at": future,
        },
        "last_release": {**transfer, "addresses": ["private_value"]},
    })
    view = CustomerTelegramDiscoveryService(store)
    before = view.for_project(project, now=now)
    assert before.last_searxng is None and before.searxng_summary == {"last_release": transfer}
    after = view.for_project(project, now=now + timedelta(minutes=20))
    assert after.last_searxng["status"] == "NO_PUBLIC_LINKS" and after.last_searxng["reserved_count"] == 0
    assert "staged_count" not in after.last_searxng and after.searxng_summary["stats_since"] == future
