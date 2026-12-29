"""An observed price is a definite exclusion in either arm. Only simulated Telegram RPCs."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_autonomous_opportunity_refresh_adaptive import adaptive_refresh  # noqa: F401
from test_telegram_paid_messages import HANDLE, PEER, TARGET, scope  # noqa: F401
from test_telegram_search_ab import design, env, start  # noqa: F401
from test_telegram_shadow_window import live_shape  # noqa: F401

from app import telegram_search_ab as ab
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_search_requests import REFRESH_NAMESPACE


def _group(url, peer):
    return DistributionOpportunityView(
        id=uuid4(), icp_id=uuid4(), platform="TELEGRAM", kind="GROUP", canonical_key=url, title="Group",
        url=url, metadata={
            "audience_decision": "CONFIRMED", "native_research_status": "VERIFIED",
            "action_target_mode": "STANDALONE_POST", "action_target_url": url, "telegram_entity_id": peer,
            "action_target_specific": False, "surface_capabilities": {"standalone_post": "AVAILABLE"},
        },
    )


@pytest.mark.parametrize("case", ["paid", "unknown", "missing", "invalid", "mixed"])
async def test_ab_records_paid_exclusion_without_masking_failures(
    env, monkeypatch, adaptive_refresh, scope, case,  # noqa: F811
):
    project, _, client, _, preflight = scope
    if case == "unknown":
        client.full = None
    price = await preflight.check_target(project, TARGET, "STANDALONE_POST")
    if case in {"missing", "invalid"}:
        price = replace(price, required_stars=None if case == "missing" else True)
    assert not price.recoverable and not price.execution_ready

    service, audience, _, _ = adaptive_refresh
    service._store = env.store
    env.store.delete(REFRESH_NAMESPACE, env.key)
    env.store.put("growth_mandate", env.key, {
        **env.store.get("growth_mandate", env.key), "allowed_actions": ["STANDALONE_POST"],
    })
    windows = start(env, design(datetime.now(UTC)))
    other = "https://t.me/other_group"

    def snapshot(product_id, hint=None):
        items = [_group(TARGET, PEER)]
        if case == "mixed":
            items.append(_group(other, PEER + 1))
        return AudienceDistributionMapView(
            product_id=product_id, top_icp_count=1, opportunity_count=len(items), opportunities=items,
        )

    async def inspect(project_id, url, mode):
        if url == other:
            return TelegramOpportunityPreflightResult("PRECHECK_FAILED", reason="MEMBERSHIP_LOOKUP_FAILED")
        assert url == TARGET and mode == "STANDALONE_POST"
        return price

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return window.start + timedelta(minutes=1)

    monkeypatch.setattr(ab, "datetime", Clock)
    monkeypatch.setattr("app.autonomous_opportunity_refresh.datetime", Clock)
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.customer_live_opportunity_service.list_for_project", lambda _: [],
    )
    join = AsyncMock(return_value={})
    monkeypatch.setattr(service, "_prepare_saved_memberships_for_review", join)
    monkeypatch.setattr(service, "_preflight_target", inspect)
    audience.snapshot = snapshot
    audience.prospect_telegram = AsyncMock()
    for window in windows:
        row, = await service.run_once(
            interval_seconds=21600, prospect_telegram=True, prepare_group_memberships=True,
        )
        join.assert_not_awaited()
        assert row["status"] == "REFRESHED" and row["telegram_ab_window"] == ab.tag(window)
        assert row["telegram_draftable_target_count"] == row["telegram_preflight_ready"] == 0
        assert row["telegram_preflight_join_required"] == row["telegram_preflight_other"] == 0
        expected = 2 if case == "mixed" else 1
        assert row["telegram_preflight_excluded"] == row["telegram_preflight_checked"] == expected
        targets = {item["handle"]: item for item in row["telegram_target_selection"]["targets"]}
        assert targets[HANDLE]["access"] == "PRECHECK_FAILED"
        if case in {"paid", "mixed"}:
            assert targets[HANDLE]["access_failure"] == "PAID_MESSAGE_REQUIRED"
            assert targets[HANDLE]["required_stars"] == 200
        if case == "unknown":
            assert targets[HANDLE]["access_failure"] == "MESSAGE_PRICE_UNKNOWN"
        assert row["telegram_preflight_blocked"] == int(case in {"paid", "mixed"})
        assert row["telegram_preflight_check_failed"] == int(case != "paid")
    result = ab.report(env.store, env.settings, windows[-1].end)
    assert result["status"] == ("observed" if case == "paid" else "incomplete")
    assert result["observed_delta_b_minus_a"] == (0 if case == "paid" else None)
    assert result["communities"] == ({"A": 0, "B": 0} if case == "paid" else None)
