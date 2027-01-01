"""Offline owner confirmation of the exact batch and shared-reserve write."""

import hashlib
import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_telegram_candidate_pilot import HEADERS
from test_telegram_candidate_pilot import env as base_env  # noqa: F401
from test_telegram_searxng import _measure

from app import telegram_candidate_pilot as form
from app import telegram_searxng as web
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService
from app.product_revisions import product_revision
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng_reserve import SEARXNG_RUN

NAMES = [f"library_group_{i:02d}" for i in range(44)]
BATCH = "\n".join(NAMES)


@pytest.fixture
def env(base_env, monkeypatch):  # noqa: F811
    e = base_env
    e.settings.telegram_searxng_enabled = True
    monkeypatch.setattr(web, "get_settings", lambda: e.settings)
    monkeypatch.setattr(
        form, "COMPARE_BATCH",
        hashlib.sha256(json.dumps(NAMES, separators=(",", ":")).encode()).hexdigest(),
    )
    key = str(e.product.id)
    profile = {"id": key, "status": "CONFIRMED", "name": "Reading",
               "description": "Book catalog", "language": "English"}
    profile["revision_id"] = product_revision(profile)
    e.store.put("product_intake", key, {"product": profile})
    e.store.put("icp_generation", key, {
        "product_id": key, "product_revision_id": profile["revision_id"],
        "icps": [{"product_id": key, "title": "Reading club"}],
    })
    stamp = datetime.now(UTC) - timedelta(seconds=10)
    for namespace, field in (
        ("customer_telegram_automation_authorization", "authorized_at"),
        ("customer_telegram_connection", "connected_at"),
    ):
        row = e.store.get(namespace, str(e.project))
        e.store.put(namespace, str(e.project), {**row, field: stamp.isoformat()})
    _measure(e.store, e.product, e.project, datetime.now(UTC), ready=1)
    assert web._candidate(e.store, key, datetime.now(UTC)).demand.needed == 0
    e.key = key
    e.post = lambda **kw: e.client.post(
        form.RESERVE_PATH, headers=HEADERS, data={"handles": BATCH, **kw},
    )
    e.reserve = lambda: e.store.get(SEARXNG_RUN, key)
    e.receipt = lambda: e.store.get(form.RECEIPTS, f"{key}:{form.COMPARE_BATCH}")
    return e


def preview(e):
    response = e.post()
    assert response.status_code == 200, response.text
    fields = dict(re.findall('name="(stamp|proof)" value="([^"]+)"', response.text))
    assert set(fields) == {"stamp", "proof"}
    assert 'type="checkbox" name="confirm" value="yes" required' in response.text
    return {**fields, "confirm": "yes"}


def test_exact_batch_owner_preview_and_single_atomic_write_when_stock_sufficient(env):
    e = env
    e.registry.upsert(
        product_id=e.product.id, canonical_key="telegram:123:community",
        title="Books", url=f"https://t.me/{NAMES[0]}", kind="CHANNEL",
        metadata={"handle": NAMES[0], "telegram_entity_id": 123},
    )
    TelegramCommunityRestrictionMemory(e.store).remember(e.project, NAMES[1], reason="WRITE_FORBIDDEN")
    before = deepcopy(e.store._payloads)
    assert e.client.get(form.RESERVE_PATH).status_code == 200
    fields = preview(e)
    assert e.store._payloads == before and not e.receipt()
    response = e.post(**fields)
    assert response.status_code == 200 and "<b>42</b>" in response.text
    assert e.reserve()["reserve_size"] == 42
    assert e.reserve()["tavily_stats"] == {"reserved": 42, "released": 0}
    assert all(row["discovery_source"] == "TAVILY" for row in e.reserve()["reserve"])
    assert e.receipt()["counts"]["KNOWN"] == 1 and e.receipt()["counts"]["RESTRICTED"] == 1
    assert e.receipt()["counts"]["RESERVED"] == 42
    assert not any(name in json.dumps(e.receipt()) for name in NAMES)
    assert not any(name in response.text for name in NAMES)
    assert len(e.registry.list_for_product(e.product.id)) == 1
    assert all(e.store._payloads[key] == value for key, value in before.items())
    after = deepcopy(e.store._payloads)
    assert response.text == e.post(**fields).text == e.client.get(form.RESERVE_PATH).text
    assert e.store._payloads == after


@pytest.mark.parametrize("bad", [
    BATCH.replace(NAMES[0], "unknown_group"),
    BATCH.replace(NAMES[0], NAMES[1]),
    BATCH.replace(NAMES[0], "<script>"),
    BATCH + "\nextra_group",
])
def test_malformed_batch_never_echoed_or_saved(env, bad):
    response = env.post(handles=bad)
    assert response.status_code == 400 and NAMES[1] not in response.text and "<script>" not in response.text
    assert not env.reserve() and not env.receipt()


@pytest.mark.parametrize("mode", ["foreign", "host", "origin", "duplicate_fields", "query", "unconfirmed"])
def test_only_explicit_same_origin_owner_confirmation(env, mode):
    fields = preview(env)
    if mode == "foreign":
        foreign = uuid4()
        env.store.put(form.CUSTOMER_ACCOUNT_NAMESPACE, str(foreign), {"id": str(foreign)})
        token = CustomerAccountService(env.store)._create_session(foreign)
        env.client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
        result = env.post(**fields)
    elif mode == "host":
        result = env.client.post(form.RESERVE_PATH, headers={**HEADERS, "Host": "foreign.example"},
                                 data={"handles": BATCH, **fields})
    elif mode == "origin":
        result = env.client.post(form.RESERVE_PATH, headers={**HEADERS, "Origin": "https://other.example"},
                                 data={"handles": BATCH, **fields})
    elif mode == "duplicate_fields":
        result = env.client.post(
            form.RESERVE_PATH, headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
            content="handles=one&handles=two",
        )
    elif mode == "query":
        result = env.client.get(form.RESERVE_PATH + "?test=1")
    else:
        result = env.post(**{k: v for k, v in fields.items() if k != "confirm"})
    assert result.status_code in (400, 404)
    assert not env.reserve() and not env.receipt()


@pytest.mark.parametrize("change", [
    "ab", "stale", "scope", "pause", "disabled", "inflight", "release", "expiry",
])
def test_recheck_live_gate_and_scope_on_every_confirmation(env, change):
    e = env
    fields = preview(e)
    if change == "ab":
        # A corrupt/stale trial record must fail closed, not authorize probing.
        e.store.put(form.ab.CONTROL, str(e.project), {"invalid": True})
    elif change == "stale":
        row = e.store.get(REFRESH_NAMESPACE, e.key)
        e.store.put(REFRESH_NAMESPACE, e.key, {**row, "last_success_at": "2001-01-01T00:00:00+00:00"})
    elif change == "scope":
        e.store.put(SEARXNG_RUN, e.key, {"scope": "wrong", "project_id": str(e.project)})
    elif change == "pause":
        namespace = "customer_telegram_automation_authorization"
        row = e.store.get(namespace, str(e.project))
        e.store.put(namespace, str(e.project), {**row, "status": "PAUSED"})
    elif change == "disabled":
        e.settings.telegram_searxng_enabled = False
    elif change == "inflight":
        e.store.put(SEARXNG_RUN, e.key, {"status": "RUNNING"})
    elif change == "release":
        e.settings.partizan_release_sha = "b" * 40
    else:
        fields["stamp"] = str(int(datetime.now(UTC).timestamp()) - 601)
    before = deepcopy(e.store._payloads)
    response = e.post(**fields)
    assert response.status_code in (404, 409), response.text
    assert e.store._payloads == before and not e.receipt()


def test_capacity_declines_entire_batch_without_eviction(env):
    e = env
    now = datetime.now(UTC)
    candidate = web._candidate(e.store, e.key, now)
    state = web._for_scope(candidate, None, now)
    entries = [{
        "handle": f"existing_group_{i}", "observed_at": now.isoformat(),
        "query_kind": "SITE", "surface": "CHANNEL", "language": "en", "engine": "bing",
    } for i in range(7)]
    e.store.put(SEARXNG_RUN, e.key, {**state, "reserve": entries, "reserve_size": len(entries)})
    before = deepcopy(e.store._payloads)
    response = e.post()
    assert response.status_code == 409 and "RESERVE_FULL: 1" in response.text
    assert e.store._payloads == before and not e.receipt()


@pytest.mark.parametrize("race", ["logout", "alias", "restriction", "reserve", "ab"])
def test_changed_snapshot_aborts_entire_write_and_receipt(env, monkeypatch, race):
    e = env
    fields = preview(e)
    replace = e.store.replace_snapshots

    def race_replace(changes, *, expected):
        if race == "logout":
            e.store.clear_namespace(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE)
        elif race == "alias":
            e.store.put(form.TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{e.key}:handle:{NAMES[0]}", {
                "product_id": e.key, "alias": f"handle:{NAMES[0]}", "registry_id": "race",
            })
        elif race == "restriction":
            TelegramCommunityRestrictionMemory(e.store).remember(
                e.project, NAMES[0], reason="WRITE_FORBIDDEN",
            )
        elif race == "reserve":
            e.store.put(SEARXNG_RUN, e.key, {"status": "RUNNING"})
        else:
            e.store.put(form.ab.CONTROL, str(e.project), {"invalid": True})
        return replace(changes, expected=expected)

    monkeypatch.setattr(e.store, "replace_snapshots", race_replace)
    response = e.post(**fields)
    assert response.status_code == 409, response.text
    assert not e.receipt() and (e.reserve() is None or e.reserve() == {"status": "RUNNING"})


def test_unknown_commit_result_is_recoverable_by_reading_receipt(env, monkeypatch):
    e = env
    fields = preview(e)
    replace = e.store.replace_snapshots

    def lost_response(changes, *, expected):
        assert replace(changes, expected=expected)
        raise RuntimeError("Response lost")

    monkeypatch.setattr(e.store, "replace_snapshots", lost_response)
    result = e.post(**fields)
    assert result.status_code == 503 and "Не повторяйте" in result.text
    assert e.receipt()["counts"]["RESERVED"] == 44
    result = e.client.get(form.RESERVE_PATH)
    assert result.status_code == 200 and "<b>44</b>" in result.text


@pytest.mark.parametrize("kind", ["configured", "malformed", "active", "scheduled", "ended", "stopped"])
def test_legacy_shadow_observation_never_contaminated(env, kind):
    from app import telegram_search_shadow as shadow
    from app import telegram_shadow_window as observation

    e = env
    fields = preview(e)
    now = datetime.now(UTC)
    if kind == "configured":
        e.settings.telegram_search_shadow_json = "synthetic-config"
    elif kind == "malformed":
        e.store.put(observation.CONTROL, str(e.project), {"invalid": True})
    else:
        starts = {
            "active": now - timedelta(hours=1), "scheduled": now + timedelta(hours=1),
            "ended": now - timedelta(days=8), "stopped": now - timedelta(hours=1),
        }
        pilot = shadow._Observed(
            project=e.project, product=e.product.id, start=starts[kind], release="a" * 40,
            objective="NEW_COMMUNITIES", adaptive_minutes=15, verify_minutes=15, collect_minutes=30,
        )
        control = observation.Window(
            pilot=pilot, binding="a" * 64, stopped=kind == "stopped",
        ).model_dump(mode="json")
        e.store.put(observation.CONTROL, str(e.project), control)
    before = deepcopy(e.store._payloads)
    # Even an ended/stopped control invalidates the old proof itself; new preview is allowed.
    response = e.post(**fields)
    assert response.status_code == 409 and e.store._payloads == before and not e.receipt()
    if kind in {"ended", "stopped"}:
        assert e.post(**preview(e)).status_code == 200
    else:
        assert e.post().status_code == 409


def test_confirmed_batch_reaches_existing_only_shortage_release(env):
    """Whole handoff: exact owner POST → saved backlog → real demand → registry."""
    from app.telegram_searxng_reserve import release, verification_plan

    e = env
    assert e.post(**preview(e)).status_code == 200
    before = deepcopy(e.store._payloads)
    now = datetime.now(UTC)
    candidate = web._candidate(e.store, e.key, now)
    assert verification_plan(e.store, candidate, e.reserve(), now) == ("ENOUGH_TARGETS", 0)
    release(e.store, candidate, e.reserve(), now)
    assert before == e.store._payloads and not e.registry.list_for_product(e.product.id)

    # A subsequent ordinary measurement, not an import override, grants one check.
    later = now + timedelta(minutes=1)
    _measure(e.store, e.product, e.project, later, ready=0)
    candidate = web._candidate(e.store, e.key, later)
    assert verification_plan(e.store, candidate, e.reserve(), later) == ("QUEUED", 1)
    release(e.store, candidate, e.reserve(), later)
    assert e.reserve()["reserve_size"] == 43
    rows = e.registry.list_for_product(e.product.id)
    assert len(rows) == 1
    row = rows[0]
    meta = row["metadata"]
    assert row["kind"] == "UNKNOWN" and meta["native_research_status"] == "NOT_CHECKED"
    assert meta["audience_decision"] == "UNKNOWN" and meta["actionability"] == "RESEARCH_ONLY"
    assert not meta["publisher_permission_verified"] and not meta.get("action_target_url")
    assert meta["discovery_source"] == "TAVILY" and meta["discovery_batch"] == form.COMPARE_BATCH
    assert e.reserve()["tavily_stats"] == {"reserved": 44, "released": 1}
    assert not e.reserve().get("stats") and not e.store.get(web.SEARXNG_SERVICE, "instance")
    assert e.receipt()["counts"]["RESERVED"] == 44  # Import result, not live reserve count.
    after = deepcopy(e.store._payloads)
    release(e.store, candidate, e.reserve(), later)
    assert e.store._payloads == after
