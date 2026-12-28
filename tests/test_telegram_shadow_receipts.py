"""Read-only, offline checks using the production checkpoint shape and an in-memory cost ledger."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app import telegram_shadow_receipts as receipts
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_discovery_stage_queue import (
    TELEGRAM_DISCOVERY_STAGE_NAMESPACE,
    TelegramDiscoveryStageQueue,
    capture_telegram_rounds,
)
from app.workspace_llm_costs import _day_namespace, record_openai_response

PRODUCT, PROJECT, OWNER = (str(uuid4()) for _ in range(3))


@pytest.fixture
def store(monkeypatch):
    state = MemoryRuntimeStateStore()
    state.put("customer_acquisition_projects", PROJECT, {
        "id": PROJECT, "product_id": PRODUCT, "customer_account_id": OWNER,
    })
    settings = SimpleNamespace(
        workspace_llm_cost_project_id=UUID(PROJECT),
        workspace_llm_cost_operator_account_id=UUID(OWNER),
        workspace_llm_cost_tariffs_json=None,
    )
    monkeypatch.setattr(receipts, "get_settings", lambda: settings)
    return state


def _record(start, end, ids):
    return {
        "status": "REFRESHED", "product_id": PRODUCT, "telegram_preflight_project_id": PROJECT,
        "attempted_at": start.isoformat(), "last_success_at": end.isoformat(),
        "adaptive_discovery_rounds": len(ids), "telegram_round_ids": ids,
    }


def _read(store, start, end, ids, **changes):
    record = {**_record(start, end, ids), **changes}
    before = deepcopy(store._payloads)
    result = receipts.search_receipts(
        store, product=PRODUCT, project=PROJECT, record=record, started=start, completed=end,
    )
    assert before == store._payloads
    assert receipts.Receipt.model_validate(result).model_dump() == result
    assert not any(v in str(result) for v in (PROJECT, PRODUCT, OWNER, "private"))
    return result


def _round(store, *, supplemental=False):
    queue = TelegramDiscoveryStageQueue(store, PRODUCT, supplemental=supplemental)
    queue.mark("registry", "SKIPPED_NO_CANDIDATES", reason="EMPTY_REGISTRY", source="REGISTRY_NATIVE_REFRESH")
    queue.mark("native", "NO_FIT", reason="NO_FIT_MATCH", source="TELETHON_NATIVE", query="private")
    queue.mark("catalog", "BLOCKED", reason="TGSTAT_HTTP_403", source="TGSTAT_PUBLIC", query="private")
    queue.mark("paid", "SKIPPED_DISABLED", reason="PAID_SEARCH_DISABLED", source="OPENAI_WEB")
    return queue


def test_each_primary_round_once_without_latest_or_supplemental(store):
    start, ids = datetime.now(UTC), []
    with capture_telegram_rounds(PRODUCT, ids):
        _round(store)
        queue = _round(store)
        queue.mark("native", "DEFERRED_COOLDOWN", reason="NATIVE_QUERY_HISTORY", source="TELETHON_NATIVE")
        queue.mark(
            "catalog", "DEFERRED_COOLDOWN", reason="NOT_DUE", source="TGSTAT_PUBLIC",
            inspection={"previous_catalog_response": "TGSTAT_HTTP_403", "catalog_wait": "PARTIZAN_24H"},
        )
        _round(store, supplemental=True)
    _round(store)
    data = _read(store, start, datetime.now(UTC), ids)
    assert data["receipt_rounds"] == data["expected_rounds"] == 2
    assert data["native_requests"] == data["tgstat_requests"] == 1
    assert data["similar_requests"] == data["paid_requests"] == 0
    assert data["window_llm_observed"] is data["window_llm_estimated_usd"] is None


@pytest.mark.parametrize("requested", [False, True, None])
def test_similar_operation_needs_explicit_confirmation(store, requested):
    start = datetime.now(UTC)
    queue = _round(store)
    reason = "SIMILAR_CHANNELS_EMPTY" if requested else "SIMILAR_SEED_UNAVAILABLE"
    queue.mark("native", "COMPLETED", reason=reason, source="TELEGRAM_SIMILAR",
               inspection={"recommendation_requested": requested})
    queue.mark("catalog", "SKIPPED_NO_CANDIDATES", reason="NO_NEW_COMMUNITIES", source="TGSTAT_PUBLIC",
               query="private")
    data = _read(store, start, datetime.now(UTC), [queue.run_id])
    assert data["native_requests"] == 0
    assert data["similar_requests"] == (int(requested) if requested is not None else None)
    assert data["tgstat_requests"] == 1


@pytest.mark.parametrize("reason,status", [
    ("COMPLETED_BILLING_UNKNOWN", "COMPLETED"), ("PROVIDER_FAILED_CHARGE_UNKNOWN", "FAILED_RETRYABLE"),
])
def test_paid_provider_attempt_is_not_a_charge_and_pre_dispatch_error_is_not_a_query(store, reason, status):
    start = datetime.now(UTC)
    queue = _round(store)
    queue.mark("native", "FAILED_RETRYABLE", reason="TelegramResearchUnavailableError",
               source="TELETHON_NATIVE", query="private")
    queue.mark("paid", status, reason=reason, source="OPENAI_WEB", query="private")
    data = _read(store, start, datetime.now(UTC), [queue.run_id])
    assert data["native_requests"] is None and data["paid_requests"] == 1
    assert data["actual_billed_usd"] is data["window_llm_estimated_usd"] is None


@pytest.mark.parametrize("action", ["duplicate", "pruned", "other_product", "stale", "partial", "wrong_id"])
def test_missing_or_unverifiable_round_never_implies_no_request(store, action):
    start = datetime.now(UTC)
    ids = [_round(store).run_id, _round(store).run_id]
    end = datetime.now(UTC)
    key = f"{PRODUCT}:{ids[1]}:catalog"
    if action == "duplicate":
        ids[1] = ids[0]
    elif action == "pruned":
        store.delete(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key)
    else:
        row = store.get(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key)
        row.update({
            "other_product": {"product_id": str(uuid4())},
            "stale": {"finished_at": (end + timedelta(1)).isoformat()},
            "partial": {"status": "PENDING"}, "wrong_id": {"id": "wrong"},
        }[action])
        store.put(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key, row)
    data = _read(store, start, end, ids)
    assert data["receipt_rounds"] == (None if action == "duplicate" else 1)
    assert data["expected_rounds"] == 2 and data["tgstat_requests"] is data["native_requests"] is None


@pytest.mark.parametrize("change", [
    {"status": "FAILED"}, {"manual_search": True}, {"product_id": PROJECT},
    {"telegram_preflight_project_id": OWNER}, {"attempted_at": "yesterday"},
])
def test_only_the_successful_scheduled_search(store, change):
    start = datetime.now(UTC)
    run = _round(store)
    assert not any(_read(store, start, datetime.now(UTC), [run.run_id], **change).values())


def _response(store, at, key, amount, *, project=PROJECT, task="DISCOVERY"):
    store.put(_day_namespace(UUID(PROJECT), at.date()), key, {
        "project_id": project, "response_key": key, "task": task,
        "observed_at": at.isoformat(), "estimated_cost_usd": amount,
    })


def test_deduplicate_window_across_utc_midnight_and_keep_partial_coverage(store):
    start = datetime(2030, 1, 1, 23, 58, tzinfo=UTC)
    end = start + timedelta(minutes=4)
    _response(store, start, "private1", "0.0015")
    _response(store, end, "private1", "0.0015")
    _response(store, end, "private2", "7.5E-7", task="AUDIENCE")
    _response(store, end, "foreign", "999", project=OWNER)
    _response(store, start, "draft", "999", task="DRAFTING")
    _response(store, end + timedelta(seconds=1), "late", "999")
    _response(store, start - timedelta(seconds=1), "early", "999")
    assert record_openai_response(
        UUID(PROJECT), {"response_id": "unpriced", "task": "telegram_paid_discovery"},
        settings=receipts.get_settings(), now=end, store=store,
    )
    data = _read(store, start, end, [])
    assert data["window_llm_observed"] == 3 and data["window_llm_priced"] == 2
    assert data["window_llm_estimated_usd"] == "0.00150075" and data["actual_billed_usd"] is None
    assert data["native_requests"] is None


def test_unpriced_is_not_zero_and_owner_change_hides_costs(store):
    start = datetime.now(UTC)
    _response(store, start, "unknown", None)
    data = _read(store, start, start, [])
    assert data["window_llm_priced"] == 0 and data["window_llm_estimated_usd"] is None
    _response(store, start, "priced", "0.00")
    assert _read(store, start, start, [])["window_llm_estimated_usd"] == "0"
    receipts.get_settings().workspace_llm_cost_operator_account_id = uuid4()
    assert _read(store, start, start, [])["window_llm_observed"] is None


@pytest.mark.parametrize("bad", [
    {"query": "private"}, {"native_requests": True}, {"tgstat_requests": -1},
    {"actual_billed_usd": "0"}, {"window_llm_estimated_usd": "1e10"},
    {"window_llm_estimated_usd": "9" * 33}, {"window_llm_estimated_usd": "<script>"},
])
def test_public_shape_bounded_even_for_untrusted_snapshots(bad):
    with pytest.raises(ValidationError):
        receipts.Receipt.model_validate(bad)
