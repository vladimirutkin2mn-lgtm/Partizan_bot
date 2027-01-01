"""Explicit owner retirement of the exact stale window, followed by normal reserve import."""

import re
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_telegram_candidate_pilot import HEADERS
from test_telegram_candidate_pilot import env as base_env  # noqa: F401
from test_telegram_searxng import _measure
from test_telegram_tavily_import import env, preview  # noqa: F401

from app import telegram_candidate_pilot as form
from app import telegram_search_shadow as shadow
from app import telegram_shadow_window as observation
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService


@pytest.fixture
def stale(env, monkeypatch):  # noqa: F811
    e = env
    e.settings.app_env = "production"
    e.now = datetime.now(UTC)
    start = e.now - timedelta(minutes=2)
    # Use an exact synthetic window within the test clock, retaining the actual old SHA.
    monkeypatch.setattr(form, "_STALE_SHADOW_START_MINUTE", start.replace(second=0, microsecond=0))
    for namespace, field in (
        ("customer_telegram_automation_authorization", "authorized_at"),
        ("customer_telegram_connection", "connected_at"),
    ):
        row = e.store.get(namespace, str(e.project))
        e.store.put(namespace, str(e.project), {**row, field: (start - timedelta(minutes=1)).isoformat()})
    monkeypatch.setattr(shadow, "get_settings", lambda: e.settings)
    monkeypatch.setattr("app.database_advisory_lock.runtime_advisory_lock", lambda *_: nullcontext(True))
    e.settings.partizan_release_sha = form._STALE_SHADOW_RELEASE
    _measure(e.store, e.product, e.project, e.now, ready=1)
    assert observation.manage(e.store, e.settings, expected_release=form._STALE_SHADOW_RELEASE,
                              action="start", now=start) == "started"
    sample = shadow.observe_web(e.store, e.now)
    assert sample is not None
    shadow.finish_web(e.store, sample, e.now)
    e.settings.partizan_release_sha = "a" * 40
    e.control_key = (observation.CONTROL, str(e.project))
    e.journal_key = (shadow.JOURNAL, str(e.project))
    e.get_close = lambda: e.client.get(form.CLOSE_STALE_PATH)
    e.post_close = lambda **kw: e.client.post(form.CLOSE_STALE_PATH, headers=HEADERS, data=kw)
    return e


def close_preview(e):
    result = e.get_close()
    assert result.status_code == 200, result.text
    assert "Завершить наблюдение" in result.text
    fields = dict(re.findall('name="(stamp|proof)" value="([^"]+)"', result.text))
    assert set(fields) == {"stamp", "proof"}
    assert 'type="checkbox" name="confirm" value="yes" required' in result.text
    return {**fields, "confirm": "yes"}


def test_real_stale_report_then_close_then_exact_reserve(stale):
    e = stale
    report = shadow.private_observation_report(e.store, now=datetime.now(UTC))
    assert report["status"] == "OTHER_RELEASE" and report["rows"]
    before = deepcopy(e.store._payloads)
    assert e.post().status_code == 409
    fields = close_preview(e)
    assert before == e.store._payloads

    response = e.post_close(**fields)
    assert response.status_code == 200 and "Наблюдение остановлено" in response.text
    expected = deepcopy(before)
    expected[e.control_key]["stopped"] = True
    assert e.store._payloads == expected
    assert e.post_close(**fields).text == e.get_close().text == response.text
    assert e.store._payloads == expected and e.reserve() is None and e.receipt() is None

    stopped = shadow.private_observation_report(e.store, now=datetime.now(UTC))
    assert stopped["status"] == "STOPPED"
    for key in ("start", "end", "release", "rows"):
        assert stopped[key] == report[key]
    # The exact reserve path still needs its own preview and confirmation.
    assert e.post(**preview(e)).status_code == 200
    assert e.receipt()["counts"]["RESERVED"] == 44
    assert e.reserve()["reserve_size"] == 44
    assert not e.registry.list_for_product(e.product.id)
    assert e.store.get(*e.journal_key) == before[e.journal_key]
    from app.telegram_searxng import _candidate
    from app.telegram_searxng_reserve import release, verification_plan

    now = datetime.now(UTC)
    candidate = _candidate(e.store, e.key, now)
    assert verification_plan(e.store, candidate, e.reserve(), now) == ("ENOUGH_TARGETS", 0)
    after = deepcopy(e.store._payloads)
    release(e.store, candidate, e.reserve(), now)
    assert e.store._payloads == after


@pytest.mark.parametrize("change", [
    "other_release", "current_release", "future", "different_start", "different_product",
    "different_project", "configured", "malformed", "journal_missing", "journal_wrong",
    "context_changed", "non_production",
])
def test_only_the_exact_stale_window_can_be_closed(stale, change):
    e = stale
    fields = close_preview(e)
    old = e.store.get(*e.control_key)
    if change == "other_release":
        old["pilot"]["release"] = "b" * 40
    elif change == "current_release":
        e.settings.partizan_release_sha = form._STALE_SHADOW_RELEASE
    elif change == "future":
        old["pilot"]["start"] = (e.now + timedelta(hours=1)).isoformat()
    elif change == "different_start":
        old["pilot"]["start"] = (e.now - timedelta(hours=1)).isoformat()
    elif change == "different_product":
        old["pilot"]["product"] = str(uuid4())
    elif change == "different_project":
        old["pilot"]["project"] = str(uuid4())
    elif change == "configured":
        e.settings.telegram_search_shadow_json = "unrelated"
    elif change == "malformed":
        old["stopped"] = 1
    elif change == "journal_missing":
        e.store.clear_namespace(shadow.JOURNAL)
    elif change == "journal_wrong":
        journal = e.store.get(*e.journal_key)
        e.store.put(*e.journal_key, {**journal, "binding": "0" * 64})
    elif change == "context_changed":
        namespace = "customer_telegram_connection"
        row = e.store.get(namespace, str(e.project))
        e.store.put(namespace, str(e.project), {**row, "status": "DISCONNECTED"})
    else:
        e.settings.app_env = "local"
    e.store.put(*e.control_key, old)
    before = deepcopy(e.store._payloads)
    assert e.get_close().status_code in (404, 409)
    assert e.post_close(**fields).status_code in (404, 409)
    assert e.store._payloads == before and not e.receipt()


@pytest.mark.parametrize("failure", [
    "foreign", "origin", "bad_proof", "expired", "no_confirm", "new_release", "lock",
])
def test_confirmation_is_bound_to_live_owner_and_preview(stale, monkeypatch, failure):
    e = stale
    fields = close_preview(e)
    if failure == "foreign":
        foreign = uuid4()
        e.store.put(form.CUSTOMER_ACCOUNT_NAMESPACE, str(foreign), {"id": str(foreign)})
        token = CustomerAccountService(e.store)._create_session(foreign)
        e.client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
    elif failure == "bad_proof":
        fields["proof"] = "0" * 64
    elif failure == "expired":
        fields["stamp"] = str(int(e.now.timestamp()) - 601)
    elif failure == "no_confirm":
        fields.pop("confirm")
    elif failure == "new_release":
        e.settings.partizan_release_sha = "b" * 40
    elif failure == "lock":
        monkeypatch.setattr(form, "runtime_advisory_lock", lambda *_: nullcontext(False))
    before = deepcopy(e.store._payloads)
    result = (e.client.post(form.CLOSE_STALE_PATH, headers={**HEADERS, "Origin": "https://other.example"},
                            data=fields) if failure == "origin" else e.post_close(**fields))
    assert result.status_code in (400, 404, 409)
    assert e.store._payloads == before


@pytest.mark.parametrize("race", ["logout", "control", "journal"])
def test_guarded_write_rejects_concurrent_changes(stale, monkeypatch, race):
    e = stale
    fields = close_preview(e)
    replace = e.store.replace_snapshots

    def changed(changes, *, expected):
        if race == "logout":
            e.store.clear_namespace(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE)
        elif race == "control":
            row = e.store.get(*e.control_key)
            e.store.put(*e.control_key, {**row, "binding": "0" * 64})
        else:
            row = e.store.get(*e.journal_key)
            e.store.put(*e.journal_key, {**row, "events": {}})
        return replace(changes, expected=expected)

    monkeypatch.setattr(e.store, "replace_snapshots", changed)
    assert e.post_close(**fields).status_code == 409
    assert not e.store.get(*e.control_key)["stopped"] and not e.receipt() and not e.reserve()


def test_unknown_outcome_requires_read_not_repeat(stale, monkeypatch):
    e = stale
    fields = close_preview(e)
    replace = e.store.replace_snapshots

    def lost(changes, *, expected):
        assert replace(changes, expected=expected)
        raise RuntimeError("lost acknowledgement")

    monkeypatch.setattr(e.store, "replace_snapshots", lost)
    result = e.post_close(**fields)
    assert result.status_code == 503 and "Не повторяйте" in result.text
    assert e.get_close().status_code == 200 and "Наблюдение остановлено" in e.get_close().text
    assert e.store.get(*e.control_key)["stopped"] and not e.reserve() and not e.receipt()


def test_other_observation_still_blocks_reserve(stale):
    e = stale
    assert e.post_close(**close_preview(e)).status_code == 200
    e.store.put(form.ab.CONTROL, str(e.project), {"invalid": True})
    before = deepcopy(e.store._payloads)
    assert e.post().status_code in (404, 409)
    assert e.store._payloads == before and not e.receipt()


def test_elapsed_window_needs_no_early_stop(stale, monkeypatch):
    e = stale
    fields = close_preview(e)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return e.now + timedelta(days=8)

    monkeypatch.setattr(form, "datetime", Later)
    before = deepcopy(e.store._payloads)
    for result in (e.get_close(), e.post_close(**fields)):
        assert result.status_code == 200 and "Срок наблюдения уже истёк" in result.text
    assert e.store._payloads == before
