"""The pilot is an additional observation only, never a discovery engine in the normal rotation."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from test_telegram_manual_sources import PROJECT, cli_args
from test_telegram_manual_sources import work as work
from test_telegram_searxng_operator import PATH
from test_telegram_searxng_operator import pilot_client as pilot_client

from app import telegram_searxng_comparison as probe
from app import telegram_source_check as command
from app.config import get_settings
from app.database_advisory_lock import runtime_advisory_lock
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, scheduled_searxng
from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_limits import ENGINES, project_due, service_due
from app.telegram_searxng_operator import PAGES, read_attempts
from tools.telegram_source_summary import summary


@pytest.fixture
async def baseline(work):
    c = work
    c.store.put(SEARXNG_RUN, c.key, {"scope": command._context(c.store).scope, "engine": "duckduckgo",
                                     "reserve_size": 0, "rotation": {"step": 2}})
    await command.execute_check(c.store, "SEARXNG", "147")
    entry, = read_attempts(c.store)
    assert entry["engine"] == "bing" and entry["query"].startswith("site:t.me/s/")
    return entry["baseline"]


def _elapsed(c):
    past = (datetime.now(UTC) - timedelta(hours=4)).isoformat()
    prior = c.store.get(SEARXNG_RUN, c.key)
    c.store.put(SEARXNG_RUN, c.key, {**prior, "next_attempt_at": past, "last_attempt_at": past})
    c.store.put(SEARXNG_SERVICE, "instance", {"history": [{"at": past, "engine": "bing"}]})
    journal = c.store.get(command.JOURNAL, c.key)
    journal["limits"]["SEARXNG"] = past
    c.store.put(command.JOURNAL, c.key, journal)
    return c.store.get(SEARXNG_RUN, c.key)


def _transport(c, monkeypatch, outcome):
    def respond(request):
        c.web.append(request)
        args = parse_qs(request.content.decode())
        assert request.url.path == "/partizan/google-compare-no-lr"
        assert args["engines"] == ["google"]
        original = parse_qs(c.web[0].content.decode())
        assert all(args[k] == original[k] for k in ("language", "pageno", "q"))
        data = {"results": [], "unresponsive_engines": [], "query": args["q"][0]}
        data["google_trace"] = {
            "request_q": "SAME", "page_q": "UNKNOWN", "http_status": 200, "lr_present": False,
            "hl": "en", "html_tme": 3, "html_card_tme": 1, "parsed_tme": 0, "headers": "secret",
        }
        if outcome == "origins":
            data["google_trace"].update(origins=["DIRECT", "GOOGLE", "QUERY", "MIXED", None], parsed_tme=4)
            data["results"] = [{"engine": "google", "url": url} for url in (
                "https://t.me/firstbooks", "https://t.me/bookshelf", "https://t.me/nestedbooks",
                "https://t.me/mixedbooks", "https://example.org",
            )]
        if outcome == "mixed":
            data["results"] = [
                {"url": url, "engine": "google", "title": "Private secret" if i > 1 else "Books"}
                for i, url in enumerate((
                    "https://t.me/samplecode", "https://t.me/s/samplecode/1", "https://t.me/+secret",
                    "https://t.me/secretbot", "https://t.me/a", "https://t.me/share/url",
                ))
            ]
            data["results"][4]["content"] = "Book club"
            data["google_trace"]["html_status"] = "TOO_LARGE"
        if outcome == "truncated":
            data["results"] = [{"engine": "google", "url": f"https://t.me/books{n}"} for n in range(21)]
        if outcome == "ten":
            data["results"] = [
                {"engine": "google", "title": f"Позиция {n}", "content": "Книги https://t.me/+secret",
                 "url": f"https://example.org/item/{n}?target=secret#private"}
                for n in range(1, 11)
            ]
        if outcome == "timeout":
            raise httpx.ReadTimeout("private")
        if outcome == "captcha":
            data["unresponsive_engines"] = [["google", "CAPTCHA secret"]]
            data["google_trace"] = {"http_status": 302, "request_q": "SAME", "lr_present": False}
        if outcome == "external":
            data["results"] = [{"url": "https://example.org", "engine": "google"}]
        if outcome == "mismatch":
            data["query"] = "wrong"
        if outcome == "other":
            data["results"] = [{"url": "https://t.me/secret", "engine": "bing"}]
        if outcome in ("success", "changed"):
            data["results"] = [{"engine": "google", "url": url} for url in (
                "https://t.me/samplecode", "https://t.me/s/OtherBooks/42?secret",
                "https://t.me/otherbooks/10", "https://t.me/+private", "https://example.org/secret",
            )]
        if outcome == "changed":
            c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
        data["google_trace"]["parsed_count"] = len(data["results"])
        if outcome in ("no_trace", "bad_q", "with_lr"):
            data["results"] = [{"engine": "google", "title": "Review", "url": "https://example.org"}]
            if outcome == "no_trace":
                del data["google_trace"]
            elif outcome == "bad_q":
                data["google_trace"]["request_q"] = "DIFFERENT"
            else:
                data["google_trace"]["lr_present"] = True
        return httpx.Response(200, json=data)

    fake = SearxngClient(httpx.MockTransport(respond))
    monkeypatch.setattr(probe, "SearxngClient", lambda: fake)


async def test_exact_pair_slot_and_private_receipt(work, baseline, pilot_client, monkeypatch):
    c = work
    _transport(c, monkeypatch, "success")
    before = deepcopy(c.store._payloads)
    assert (await probe.compare(c.store, baseline))["state"] == "NO_DATA"
    assert c.store._payloads == before
    queued = await probe.compare(c.store, baseline, execute=True, run_id="151")
    assert queued["state"] == "QUEUED" and queued["reason"] == "COOLDOWN"
    assert (await probe.compare(c.store, baseline)) == queued
    assert len(c.web) == 1
    prior = _elapsed(c)
    now = datetime.now(UTC)
    assert (await probe.compare(c.store, baseline, execute=True, run_id="152"))["state"] == "REPLAYED"
    await scheduled_searxng(c.store)
    result = await probe.compare(c.store, baseline)
    assert result == {"state": "COMPLETED", "reason": None, "checked": 5, "found": 2, "extra": 1}
    assert await probe.compare(c.store, baseline) == result
    assert (await probe.compare(c.store, baseline, execute=True, run_id="153"))["state"] == "REPLAYED"
    assert (await command.execute_check(c.store, "ALL", "151"))["state"] == "REPLAYED"
    assert len(c.web) == 2 and not c.transport.calls and not c.provider.calls and not c.catalog.called
    current = c.store.get(SEARXNG_RUN, c.key)
    assert current == {**prior, "next_attempt_at": current["next_attempt_at"]}
    assert project_due(current) >= now + timedelta(minutes=90)
    shared = c.store.get(SEARXNG_SERVICE, "instance")
    assert shared["history"][-1]["engine"] == "google" and "google" not in ENGINES
    assert service_due(shared, now) >= now + timedelta(minutes=45)
    private = pilot_client.get(PATH + "?baseline=" + baseline).text
    assert "https://t.me/s/otherbooks/42" in private and "только в Google 1" in private
    assert "secret" not in str(c.store.get(PAGES, c.key)) and "private" not in private
    assert "otherbooks" not in str(c.store.get(command.JOURNAL, c.key))
    with pytest.raises(ValueError):
        summary(json.dumps({**result, "query": "hidden"}).encode(), "GOOGLE_COMPARE", "true")


@pytest.mark.parametrize(("mode", "reason"), [
    ("timeout", "UNKNOWN"), ("captcha", "CAPTCHA"), ("changed", "UNKNOWN"),
    ("mismatch", "INVALID_RESPONSE"), ("other", "INVALID_RESPONSE"), ("empty", "NO_PARSED_RESULTS"),
    ("external", None),
])
async def test_ambiguity_empty_and_refusal(work, baseline, monkeypatch, mode, reason):
    _elapsed(work)
    _transport(work, monkeypatch, mode)
    result = await probe.compare(work.store, baseline, execute=True, run_id="165")
    assert result["reason"] == reason
    if mode == "external":
        assert result["found"] == result["extra"] == 0 and result["checked"] == 1
    elif mode == "empty":
        assert "found" not in result and result["state"] == "FAILED"
        assert read_attempts(work.store)[0]["google"]["status"] == reason
        assert reason in summary(json.dumps(result).encode(), "GOOGLE_COMPARE", "true")
    else:
        assert result["state"] == "FAILED"
        assert "found" not in result and "otherbooks" not in str(work.store.get(PAGES, work.key))
    if mode == "captcha":
        waits = work.store.get(SEARXNG_SERVICE, "instance")["engine_waits"]
        assert set(waits) == {"google"}
    assert "secret" not in str(work.store.get(PAGES, work.key))
    await probe.compare(work.store, baseline, execute=True, run_id="166")
    assert len(work.web) == 2


@pytest.mark.parametrize("block", [
    "missing", "expired", "busy", "owner", "wait", "ab", "damaged", "full", "paused", "manual",
])
async def test_reject_before_network(work, baseline, block):
    c = work
    prior = _elapsed(c)
    now = datetime.now(UTC)
    if block == "busy":
        with runtime_advisory_lock(c.store, "searxng_worker_lock", "instance"):
            result = await probe.compare(c.store, baseline, execute=True, run_id="151")
            assert result["state"] == "QUEUED"
        assert len(c.web) == 1
        return
    if block == "expired":
        old = c.store.get(PAGES, c.key)
        old["attempts"][0]["started_at"] = (now - timedelta(days=32)).isoformat()
        c.store.put(PAGES, c.key, old)
    if block == "missing":
        baseline = "a" * 24
    if block == "owner":
        c.store.delete(PROJECT, str(c.project))
    if block == "wait":
        until = (now + timedelta(days=1)).isoformat()
        c.store.put(SEARXNG_SERVICE, "instance", {"engine_waits": {"google": until}})
    if block == "ab":
        plan = probe.ab.Plan(
            scope="e" * 64, objective="NEW_COMMUNITIES", seed=1, start=now, pairs=2, minutes=360,
            caps=probe.ab.Requests(native=0, similar=0, tgstat=0, paid=0, web=2),
            budget_usd_cents=0, attribution_minutes=0,
        )
        trial = probe.ab._Trial(release="e" * 40, inventory="b" * 64, plan=plan)
        c.store.put(probe.ab.CONTROL, str(c.project), probe.ab._pack(trial))
    if block == "damaged":
        c.store.put(probe.ab.CONTROL, str(c.project), {"stopped": False})
    if block == "manual":
        journal = c.store.get(command.JOURNAL, c.key)
        journal["limits"]["SEARXNG"] = (now + timedelta(minutes=13)).isoformat()
        c.store.put(command.JOURNAL, c.key, journal)
    if block == "full":
        c.store.put(SEARXNG_RUN, c.key, {**prior, "reserve_size": 50})
    if block == "paused":
        c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
    before = deepcopy(c.store._payloads)
    result = await probe.compare(c.store, baseline, execute=True, run_id="170")
    if block in ("manual", "wait"):
        assert result["state"] == "QUEUED" and result["reason"] == "COOLDOWN"
        assert len(work.web) == 1 and "found" not in result
        assert c.store.get(SEARXNG_SERVICE, "instance") == before[SEARXNG_SERVICE, "instance"]
        return
    assert result["state"] in ("BLOCKED", "SKIPPED")
    assert "found" not in result and len(work.web) == 1 and before == c.store._payloads


def test_cli_and_public_summary(work, baseline, monkeypatch, capsys):
    _elapsed(work)
    _transport(work, monkeypatch, "success")
    for key, value in (("app_env", "production"), ("runtime_storage", "database"),
                       ("partizan_release_sha", "d" * 40)):
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(command, "get_runtime_store", lambda: work.store)
    args = [*cli_args(), "--request-id", "489", "--bing-attempt", baseline]
    with pytest.raises(SystemExit):
        command.main(args)
    args[args.index("ALL")] = "GOOGLE_COMPARE"
    assert command.main(args) == 0
    assert "NO_DATA" in summary(capsys.readouterr().out.encode(), "GOOGLE_COMPARE", "false")
    assert len(work.web) == 1
    assert command.main([*args, "--execute"]) == 0
    raw = capsys.readouterr().out.encode()
    assert "только у Google 1" in summary(raw, "GOOGLE_COMPARE", "true")
    assert b"otherbooks" not in raw and baseline.encode() not in raw


@pytest.mark.parametrize("trace", [
    {"http_status": 301}, {"http_status": 206}, {"request_q": "DIFFERENT"}, {"input_q": "DIFFERENT"},
])
async def test_refuse_unmatched_or_incomplete_bing_page(work, baseline, trace):
    _elapsed(work)
    stored = work.store.get(PAGES, work.key)
    stored["attempts"][0]["bing_trace"] = trace
    work.store.put(PAGES, work.key, stored)
    assert "baseline" not in read_attempts(work.store)[0]
    result = await probe.compare(work.store, baseline, execute=True, run_id="550")
    assert result == {"state": "BLOCKED", "reason": "NO_BASELINE"} and len(work.web) == 1


async def test_unknown_result_survives_older_worker_rewriting_history(work, baseline, monkeypatch):
    _elapsed(work)
    _transport(work, monkeypatch, "timeout")
    old_page = deepcopy(work.store.get(PAGES, work.key))
    result = await probe.compare(work.store, baseline, execute=True, run_id="501")
    assert result == {"state": "FAILED", "reason": "UNKNOWN"}
    # A release predating Google retains Bing, dropping the new optional fields.
    work.store.put(PAGES, work.key, old_page)
    _elapsed(work)
    assert (await probe.compare(work.store, baseline)) == result
    assert read_attempts(work.store)[0]["google"] == {"status": "UNKNOWN"}
    assert (await probe.compare(work.store, baseline, execute=True, run_id="502"))["state"] == "REPLAYED"
    assert len(work.web) == 2 and work.store.get(command.RECEIPTS, "502") is None


async def test_prior_engine_without_comparison_route_does_not_fall_back(work, baseline, monkeypatch):
    _elapsed(work)

    def legacy(request):
        work.web.append(request)
        assert request.url.path == "/partizan/google-compare-no-lr"
        return httpx.Response(404)

    monkeypatch.setattr(probe, "SearxngClient", lambda: SearxngClient(httpx.MockTransport(legacy)))
    result = await probe.compare(work.store, baseline, execute=True, run_id="520")
    assert result == {"state": "FAILED", "reason": "UNKNOWN"}
    assert len(work.web) == 2 and work.web[-1].url.path != "/search"


async def test_google_ten_positions_zero_links_remain_explainable(work, baseline, pilot_client, monkeypatch):
    _elapsed(work)
    _transport(work, monkeypatch, "ten")
    result = await probe.compare(work.store, baseline, execute=True, run_id="610")
    assert result == {"state": "COMPLETED", "checked": 10, "found": 0, "extra": 0, "reason": None}
    report = pilot_client.get(PATH + "?baseline=" + baseline).text
    assert report.count("Google #") == 10
    assert "Google #10 · Позиция 10" in report
    assert "https://example.org/item/10" in report and "Описание · Книги" in report
    assert report.split("Google #1 · ")[1].count("(NOT_TELEGRAM)") == 10
    assert "Возможна переадресация" in report
    assert "Запрос к Google и план Partizan · совпадает" in report
    assert "hl · en" in report and "lr · отсутствует" in report
    assert "t.me в HTML · 3" in report and "в карточках · 1" in report
    assert "После разбора Google · 10 позиций, из них t.me · 0" in report
    assert "secret" not in str(work.store.get(PAGES, work.key)) and "secret" not in report
    assert not any(word in json.dumps(result) for word in ("html_tme", "example.org", "trace"))
    assert len(work.web) == 2 and await probe.compare(work.store, baseline) == result


@pytest.mark.parametrize(("mode", "reason", "signal"), [
    ("no_trace", "UNVERIFIED", "lr · нет данных"),
    ("with_lr", "UNVERIFIED", "lr · присутствует"),
    ("bad_q", "UNVERIFIED", "Запрос к Google и план Partizan · отличается"),
    ("truncated", "TRUNCATED", "Google #21"),
    ("empty", "NO_PARSED_RESULTS", "Основные ссылки t.me в карточках · 1"),
    ("captcha", "CAPTCHA", "HTTP Google · 302"),
    ("timeout", "UNKNOWN", "HTTP Google · нет данных"),
])
async def test_failed_comparison_has_no_counts_or_retry(work, baseline, pilot_client, monkeypatch,
                                                        mode, reason, signal):
    _elapsed(work)
    _transport(work, monkeypatch, mode)
    result = await probe.compare(work.store, baseline, execute=True, run_id="611")
    assert result == {"state": "FAILED", "reason": reason}
    assert await probe.compare(work.store, baseline) == result
    assert reason in summary(json.dumps(result).encode(), "GOOGLE_COMPARE", "true")
    report = pilot_client.get(PATH + "?baseline=" + baseline).text
    assert signal in report and "Уникальные адреса · Bing" not in report
    if reason == "UNVERIFIED":
        assert "Google #1 · Review" in report and "Точный запрос без языкового фильтра" in report
    assert (await probe.compare(work.store, baseline, execute=True, run_id="612"))["state"] == "REPLAYED"
    assert len(work.web) == 2


async def test_google_rejection_details_survive_next_page_and_are_rechecked(
    work, baseline, pilot_client, monkeypatch,
):
    _elapsed(work)
    _transport(work, monkeypatch, "mixed")
    result = await probe.compare(work.store, baseline, execute=True, run_id="613")
    assert result["found"] == 1 and result["checked"] == 6
    assert "secret" not in str(work.store.get(PAGES, work.key))
    _elapsed(work)
    await command.execute_check(work.store, "SEARXNG", "614")
    assert len(work.web) == 3
    private = pilot_client.get(PATH + "?baseline=" + baseline).text
    assert "Google #1 · Books" in private and "есть у Bing" in private
    assert "страница больше 2 МиБ" in private and "в HTML · нет данных" in private
    invalid = private.split("Google #5 · ")[1].split("Google #6 · ")[0]
    assert "Описание · Book club" in invalid and "(HANDLE)" in invalid
    assert "secret" not in private
    for reason in ("CANDIDATE", "DUPLICATE", "PRIVATE", "BOT", "INVALID", "SERVICE"):
        assert f"({reason})" in private.split("Google #1 · ")[1]
    saved = work.store.get(PAGES, work.key)
    receipt = saved["attempts"][1]["google"]
    receipt["trace"].update(hl="hidden", html_tme=True, request_q="hidden", cookies="hidden")
    receipt["positions"][0]["title"] = "<script>hidden</script>Books"
    receipt["positions"][2].update(url="https://example.org/", title="hidden")
    work.store.put(PAGES, work.key, saved)
    report = pilot_client.get(PATH + "?baseline=" + baseline).text
    assert "hidden" not in report and "UNVERIFIED" in report and "Google #1 · Books" in report
    assert "hidden" not in str(read_attempts(work.store))
    receipt["positions"][1]["reason"] = "hidden"
    work.store.put(PAGES, work.key, saved)
    assert "positions" not in read_attempts(work.store)[1]["google"]
    assert "hidden" not in pilot_client.get(PATH + "?baseline=" + baseline).text
    assert len(work.web) == 3


async def test_legacy_google_pair_cannot_be_relabelled_or_resubmitted(work, baseline, pilot_client):
    _elapsed(work)
    saved = work.store.get(PAGES, work.key)
    saved["attempts"][0]["google"] = {
        "at": datetime.now(UTC).isoformat(), "run_id": "615", "status": "COMPLETED",
        "links": [None, "https://t.me/samplecode"], "trace": {"lr_present": False},
    }
    work.store.put(PAGES, work.key, saved)
    report = pilot_client.get(PATH + "?baseline=" + baseline).text
    assert "Google #2 · https://t.me/samplecode · есть у Bing" in report
    assert "Подробности позиций Google недоступны" in report and "lr · отсутствует" not in report
    assert (await probe.compare(work.store, baseline))["checked"] == 2
    assert (await probe.compare(work.store, baseline, execute=True, run_id="616"))["state"] == "REPLAYED"
    assert len(work.web) == 1


async def test_google_card_origins_are_private_and_checked(work, baseline, pilot_client, monkeypatch):
    _elapsed(work)
    _transport(work, monkeypatch, "origins")
    result = await probe.compare(work.store, baseline, execute=True, run_id="617")
    assert result == {"state": "COMPLETED", "reason": None, "checked": 5, "found": 4, "extra": 4}
    report = pilot_client.get(PATH + "?baseline=" + baseline).text
    hits = report.split("Google #")[1:]
    assert "Прямая ссылка t.me" in hits[0] and "Переход Google" in hits[1]
    assert "параметра q" in hits[2] and "Прямая ссылка t.me" not in hits[2]
    assert "нескольких типов" in hits[3] and "Источник адреса" not in hits[4]
    for invalid in (["DIRECT"], ["secret"] * 5, ["QUERY", None, True, 1, {}]):
        saved = work.store.get(PAGES, work.key)
        saved["attempts"][0]["google"]["trace"]["origins"] = invalid
        work.store.put(PAGES, work.key, saved)
        assert "origins" not in read_attempts(work.store)[0]["google"]["trace"]
        assert "secret" not in pilot_client.get(PATH + "?baseline=" + baseline).text
    assert len(work.web) == 2


async def test_queued_baseline_is_not_evicted_before_google(work, baseline, monkeypatch):
    from test_telegram_searxng import _measure

    from app.telegram_searxng import SearxngExpansion
    from app.telegram_searxng_history import ATTEMPTS

    c = work
    _elapsed(c)
    _transport(c, monkeypatch, "success")
    now = datetime.now(UTC)
    due = now + timedelta(minutes=110)
    _measure(c.store, c.product, c.project, now)
    snapshot = c.store.get(PAGES, c.key)
    row, = snapshot["attempts"]
    start = datetime.fromisoformat(row["started_at"])
    # All slots newer than the chosen baseline are occupied.
    newer = [{**row, "started_at": (start + timedelta(microseconds=i)).isoformat()}
             for i in range(ATTEMPTS - 1, 0, -1)]
    c.store.put(PAGES, c.key, {**snapshot, "attempts": [*newer, row]})
    c.store.put(SEARXNG_SERVICE, "instance", {"engine_waits": {"google": due.isoformat()}})
    assert (await probe.compare(c.store, baseline, execute=True, run_id="655"))["state"] == "QUEUED"
    worker = SearxngExpansion(c.store, enabled=True)
    await worker.run_once(now=now)
    assert len(c.web) == 1
    await worker.run_once(now=due)
    assert len(c.web) == 2 and parse_qs(c.web[-1].content.decode())["engines"] == ["google"]



async def test_pair_cancellation_remains_visible_without_replaying(work, baseline, pilot_client, monkeypatch):
    c = work
    assert (await probe.compare(c.store, baseline, execute=True, run_id="662"))["state"] == "QUEUED"
    assert "QUEUED" in pilot_client.get(PATH + "?baseline=" + baseline).text
    monkeypatch.setattr(get_settings(), "partizan_release_sha", "f" * 40)
    await scheduled_searxng(c.store)
    saved = await probe.compare(c.store, baseline)
    assert "CANCELLED" in summary(json.dumps(saved).encode(), "GOOGLE_COMPARE", "false")
    assert "CANCELLED" in pilot_client.get(PATH + "?baseline=" + baseline).text
    assert len(c.web) == 1
