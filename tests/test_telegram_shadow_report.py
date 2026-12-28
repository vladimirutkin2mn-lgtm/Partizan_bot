import json
import sys
from datetime import UTC
from types import SimpleNamespace

import pytest

from app import telegram_shadow_report as cli

AT = "2026-12-27T23:15:00+00:00"
WEB = {
    "stage": "WEB", "at": AT, "deadline": AT, "tasks": 2, "covered": 1, "a": "WAIT",
    "b": "VERIFY", "reason": "GAP", "target": "COMMENT", "collection": "QUEUED",
    "verification": "ENOUGH_TARGETS", "attempted": False, "reserved": 0, "released": None,
}
ADAPT = {
    **WEB, "stage": "ADAPTIVE", "a": "ADAPT", "b": "ADAPT", "attempted": None,
    "reserved": None, "collection": "NA", "verification": "NA",
}


def test_only_known_pairs_and_observed_web_evidence():
    rows = [WEB, ADAPT, {**WEB, "b": "UNKNOWN", "attempted": True, "reserved": None}]
    counts = cli.summary(rows)
    assert counts["snapshots"] == 3 and counts["unknown"] == 1
    assert counts["comparable"] == 2 and counts["agreed"] == counts["different"] == 1
    assert counts["stages"]["ADAPTIVE"]["agreed"] == 1
    assert counts["stages"]["WEB"]["different"] == 1
    assert counts["a_observed"] == {
        "attempted": {"sum": 1, "observed": 2},
        "reserved": {"sum": 0, "observed": 1},
        "released": {"sum": None, "observed": 0},
    }
    assert counts["b_observed"] is None
    assert "covered" not in counts
    html = cli.render_html({"status": "FINISHED", "rows": rows, "start": AT, "end": AT})
    assert "28.12.2026 02:15" in html and ">100%<" in html and ">0%<" in html
    assert "Снимков с данными 1 из 2" in html and "контрольном плане" in html
    assert "Ещё один раунд" in html and "Результат B не измеряется" in html


@pytest.mark.parametrize("status", ["EMPTY", "UNAVAILABLE", "FINISHED"])
def test_missing_history_never_implies_no_search(status):
    html = cli.render_html({"status": status, "rows": []})
    assert "Нет доступных снимков" in html and ">0%<" not in html and "<table>" not in html
    assert cli.summary([])["a_observed"]["attempted"]["sum"] is None


@pytest.mark.parametrize("args", [[], ["--html"]])
def test_read_only_command_exports_only_safe_fields(monkeypatch, capsys, args):
    raw = '<script>alert("private")</script>'
    calls = []
    store = object()

    def read(source, *, now):
        calls.append((source, now.tzinfo))
        row = {**WEB, "raw": raw, "reason": raw, "at": raw, "b": raw, "attempted": raw}
        return {"status": "OK", "rows": [row], "extra": raw}

    monkeypatch.setitem(sys.modules, "app.telegram_search_shadow", SimpleNamespace(report=read))
    monkeypatch.setattr(cli, "get_runtime_store", lambda: store)
    assert cli.main(args) == 0
    assert calls == [(store, UTC)]
    output = capsys.readouterr().out
    assert "private" not in output and "<script" not in output and "https://" not in output
    if args:
        assert "Неполные данные" in output and ">0%<" not in output
    else:
        data = json.loads(output)
        assert data["summary"]["unknown"] == 1 and data["rows"][0]["attempted"] is None


def test_read_error_no_leak_or_retry(monkeypatch, capsys):
    def fail(store, *, now):
        raise ValueError("private")

    monkeypatch.setitem(sys.modules, "app.telegram_search_shadow", SimpleNamespace(report=fail))
    monkeypatch.setattr(cli, "get_runtime_store", object)
    assert cli.main([]) == 2
    output = capsys.readouterr().out
    assert "private" not in output and json.loads(output)["summary"] is None


def test_unknown_stage_or_unrelated_action_cannot_inflate_agreement():
    invalid = [{**WEB, "stage": "PRIVATE", "a": "WAIT", "b": "WAIT"}, {**ADAPT, "a": "COLLECT"}]
    counts = cli.summary(invalid)
    assert counts["unknown"] == 2 and counts["difference_rate"] is None
    assert counts["a_observed"]["attempted"] == {"observed": 0, "sum": None}
    html = cli.render_html({"status": "OK", "rows": invalid})
    assert "PRIVATE" not in html and "Нет сопоставимых пар" in html
    assert "Передать на проверку" not in html
