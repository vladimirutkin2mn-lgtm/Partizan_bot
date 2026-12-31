"""Compete for a real scheduled turn with synthetic HTTP and the operator CLI."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import pytest
from test_telegram_manual_sources import PROJECT, cli_args
from test_telegram_manual_sources import work as work
from test_telegram_searxng import _measure
from test_telegram_searxng_google import QUERY, _code, _fake
from test_telegram_searxng_operator import PATH
from test_telegram_searxng_operator import pilot_client as pilot_client

from app import telegram_searxng as worker
from app import telegram_searxng_comparison as probe
from app import telegram_searxng_google as google
from app import telegram_source_check as command
from app.config import get_settings
from app.telegram_searxng_limits import PROJECT_GAP
from tools.telegram_source_summary import summary


@pytest.fixture
def clock(work, monkeypatch):
    class Clock(datetime):
        at = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    for module in (worker, probe, google, command):
        monkeypatch.setattr(module, "datetime", Clock)
    for key, value in (("app_env", "production"), ("runtime_storage", "database"),
                       ("partizan_release_sha", "d" * 40)):
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(command, "get_runtime_store", lambda: work.store)
    return Clock


def _request(args, capsys, *, execute=False):
    assert command.main([*args, "--execute"] if execute else args) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("case", ["ok", "timeout", "pause", "release", "read_only"])
def test_manual_google_wins_first_eligible_worker_turn(work, pilot_client, clock, monkeypatch, capsys, case):
    c = work
    _fake(c, monkeypatch, case)
    _measure(c.store, c.product, c.project, clock.at)
    asyncio.run(worker.scheduled_searxng(c.store))
    assert len(c.web) == 1
    code = _code(pilot_client)
    args = [*cli_args(), "--request-id", "704", "--google-query", code]
    args[args.index("ALL")] = "GOOGLE_SEARCH"
    due = clock.at + PROJECT_GAP
    before = deepcopy(c.store._payloads)
    assert _request(args, capsys)["reason"] == "COOLDOWN"
    assert c.store._payloads == before
    if case != "read_only":
        queued = _request(args, capsys, execute=True)
        assert queued["state"] == "QUEUED"
        assert datetime.fromisoformat(queued["retry_at"]) == due
        public = summary(json.dumps(queued).encode(), "GOOGLE_SEARCH", "true")
        assert "QUEUED" in public and code not in public and QUERY not in public
    assert len(c.web) == 1
    clock.at = due - timedelta(seconds=1)
    asyncio.run(worker.scheduled_searxng(c.store))
    assert len(c.web) == 1
    if case == "pause":
        c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
    if case == "release":
        monkeypatch.setattr(get_settings(), "partizan_release_sha", "a" * 40)
    clock.at = due
    asyncio.run(worker.scheduled_searxng(c.store))
    asyncio.run(worker.scheduled_searxng(c.store))
    if case in ("pause", "release", "read_only"):
        assert all(parse_qs(req.content.decode())["engines"] != ["google"] for req in c.web)
        if case == "read_only":
            assert len(c.web) == 2
        return
    assert len(c.web) == 2
    request = c.web[1]
    assert request.url.path == "/partizan/google-compare-no-lr"
    body = parse_qs(request.content.decode())
    assert body["q"] == [QUERY] and body["language"] == ["en"] and body["engines"] == ["google"]
    history = c.store.get(worker.SEARXNG_SERVICE, "instance")["history"]
    assert len(history) == 2 and history[1] == {"at": due.isoformat(), "engine": "google"}
    private = pilot_client.get(PATH + "?google=704")
    assert private.status_code == 200 and QUERY in private.text
    result = _request(args, capsys)
    if case == "timeout":
        assert result == {"state": "FAILED", "reason": "UNKNOWN"}
    else:
        assert result == {"state": "COMPLETED", "reason": None, "checked": 4, "found": 1}
    clock.at += PROJECT_GAP
    asyncio.run(worker.scheduled_searxng(c.store))
    assert _request(args, capsys, execute=True)["state"] == "REPLAYED"
    assert len([r for r in c.web if r.url.path == request.url.path]) == 1
    assert not c.provider.calls and not c.transport.calls and not c.catalog.called
