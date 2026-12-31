"""Public Actions boundary. Render only enumerated codes, bounded counts and Moscow times."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

# This runner has no production libraries installed. Keep the public projection
# independent of private fields the worker may add for its local diagnostics.
SOURCES = {"POSTS", "LINKS", "NATIVE", "SIMILAR", "TGSTAT", "SEARXNG"}
STATES = {"QUEUED", "COMPLETED", "PARTIAL", "FAILED", "SKIPPED", "NO_DATA",
          "BLOCKED", "IN_PROGRESS", "REPLAYED"}
REASONS = set("""
    PAUSED INACTIVE SETUP_REQUIRED SEARCH_IN_PROGRESS RETRY FLOOD_WAIT COOLDOWN DISABLED
    NO_CATEGORY RESERVE_FULL NO_CHANNELS SIMILAR_NEEDS_TEXT_SEARCH POSTS_CHECKED INSPECTION_UNAVAILABLE
    INSPECTION_FAILED PARTIAL_INSPECTION NO_ELIGIBLE_CHANNELS LINKS_SCANNED NATIVE_LEADS_STAGED
    NO_NEW_COMMUNITIES SIMILAR_CHANNELS_STAGED SIMILAR_CHANNELS_EMPTY NATIVE_QUERY_NOT_PLANNED
    NATIVE_RESEARCH_UNAVAILABLE NATIVE_QUERY_ALREADY_ATTEMPTED NATIVE_DAY_CLAIMED NATIVE_QUERY_HISTORY
    TELEGRAM_FLOOD_WAIT SIMILAR_CHANNELS_DISABLED SIMILAR_CHANNELS_COOLDOWN SIMILAR_NO_ELIGIBLE_SEED
    SIMILAR_SEED_UNAVAILABLE STALE_SCOPE NO_QUERY RETRYABLE_FAILED NOT_DUE ALREADY_CLAIMED
    TGSTAT_HTTP_403 TGSTAT_HTTP_429 TGSTAT_HTTP_503 STAGED_UNVERIFIED SOURCE_HTTP_ERROR SOURCE_UNAVAILABLE
    FORMAT_UNKNOWN NO_VALID_COMMUNITIES RESERVED NO_PUBLIC_LINKS BLOCKED RATE_LIMITED TIMEOUT UNAVAILABLE
    INVALID_RESPONSE ENGINE_UNAVAILABLE ENGINE_RATE_LIMITED ENGINE_BLOCKED RESPONSE_TOO_LARGE
    OWNER_CHANGED NO_DATA EXPERIMENT_ACTIVE UNKNOWN
""".split())
REJECTIONS = set("""
    PRIVATE BOT UNSUPPORTED SELF_LINK DUPLICATE DEFERRED KNOWN RESTRICTED FORMAT_DISABLED INVALID
    UNVERIFIED SEED_CHANGED IN_RESERVE RESERVE_FULL LIMIT SERVICE NOT_TELEGRAM NO_PUBLIC_LINK
""".split())
TAGS = {
    "engine": {"duckduckgo", "bing"},
    "language": {"ru", "en"},
    "surface": {"CHANNEL", "GROUP"},
    "detail": {"CAPTCHA", "DENIED", "RATE_LIMIT", "TIMEOUT", "OTHER"},
}
COUNTS = ("checked", "found", "added")
FIELDS = {
    "source", "status", "reason", "attempted", "recorded_at", "retry_at", "http_status", "rejected",
    *TAGS, *COUNTS,
}
MAX_BYTES = 32 * 1024
MSK = timezone(timedelta(hours=3))


def _count(value):
    if value is None:
        return "—"
    if type(value) is not int or not 0 <= value <= 10_000_000:
        raise ValueError
    return str(value)


def _time(value):
    stamp = datetime.fromisoformat(value)
    if not stamp.tzinfo:
        raise ValueError
    return stamp.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S")


def _details(row):
    tags = []
    for key, allowed in TAGS.items():
        if row.get(key) is not None:
            if row[key] not in allowed:
                raise ValueError
            tags.append(row[key])
    code = row.get("http_status")
    if code is not None:
        if type(code) is not int or not 100 <= code <= 599:
            raise ValueError
        tags.append(f"HTTP {code}")
    rejected = row.get("rejected")
    if rejected is not None:
        if not isinstance(rejected, dict) or rejected.keys() - REJECTIONS:
            raise ValueError
        tags.extend(f"{kind} {_count(count)}" for kind, count in sorted(rejected.items()))
    return ", ".join(tags) or "—"


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _google(data, execute, *, paired):
    blocked = {"SETUP_REQUIRED", "SEARCH_IN_PROGRESS", "DISABLED", "STALE_SCOPE", "EXPERIMENT_ACTIVE",
               "PAUSED", "INACTIVE", "ALREADY_CLAIMED", "RESERVE_FULL", "COOLDOWN"}
    blocked.add("NO_BASELINE" if paired else "NO_QUERY")
    failed = {"NO_PARSED_RESULTS", "CAPTCHA", "BLOCKED", "RATE_LIMITED", "UNKNOWN", "TRUNCATED",
              "ENGINE_BLOCKED", "UNVERIFIED",
              "ENGINE_RATE_LIMITED", "ENGINE_UNAVAILABLE", "INVALID_RESPONSE", "RESPONSE_TOO_LARGE"}
    if not isinstance(data, dict):
        raise ValueError
    state, reason = data["state"], data["reason"]
    if not paired and state == "READY" and execute == "false" and data == {"state": "READY", "reason": None}:
        return "### Проверка · Google · READY\nЗапрос не отправлен."
    label = "Запуск" if execute == "true" else ("Сохранённое сравнение" if paired else "Проверка")
    if (state == "CANCELLED" and execute == "false"
            and data == {"state": "CANCELLED", "reason": None}):
        return "### Google · CANCELLED\nЗаявка отменена до обращения к поисковику."
    if state == "QUEUED":
        if set(data) != {"state", "reason", "retry_at"} or reason != "COOLDOWN":
            raise ValueError
        return (f"### {label} · Google · QUEUED\n"
                f"В очереди. Воркер выполнит запрос автоматически не раньше {_time(data['retry_at'])} МСК. "
                "Повторный запуск не нужен.")
    if state == "COMPLETED":
        fields = {"state", "reason", "checked", "found"}
        if paired:
            fields.add("extra")
        if set(data) != fields or reason is not None:
            raise ValueError
        n, found = _count(data["checked"]), _count(data["found"])
        if not 0 <= int(found) <= int(n) <= 100 or not int(n):
            raise ValueError
        comparison = ""
        if paired:
            extra = _count(data["extra"])
            if not 0 <= int(extra) <= int(found):
                raise ValueError
            comparison = f", только у Google {extra}"
        return (f"### {label} · Google · COMPLETED\n"
                f"Результатов {n}, уникальных адресов {found}{comparison}. В резерве +0.")
    if (data.keys() - {"state", "reason", "retry_at"} or not (
        (state == "NO_DATA" and reason is None)
        or (state in {"BLOCKED", "SKIPPED", "REPLAYED"} and reason in blocked)
        or (state == "FAILED" and reason in failed)
    )):
        raise ValueError
    retry = " · доступно с " + _time(data["retry_at"]) + " МСК" if data.get("retry_at") else ""
    return f"### {label} · Google · {state} · {reason or '—'}{retry}"


def summary(raw: bytes, source: str, execute: str) -> str:
    if len(raw) > MAX_BYTES or len(raw.splitlines()) != 1 or execute not in {"true", "false"}:
        raise ValueError
    data = json.loads(raw, object_pairs_hook=_unique)
    if source in ("GOOGLE_COMPARE", "GOOGLE_SEARCH"):
        return _google(data, execute, paired=source == "GOOGLE_COMPARE")
    if (
        not isinstance(data, dict) or data.keys() - {"state", "source", "reports", "reason"}
        or source not in SOURCES | {"ALL"} or data["source"] != source or data["state"] not in STATES
        or (data.get("reason") is not None and data["reason"] not in REASONS)
        or not isinstance(data["reports"], list) or len(data["reports"]) > len(SOURCES)
    ):
        raise ValueError
    label = "Запуск" if execute == "true" else "Сохранённый отчёт"
    lines = [f"### {label} · {source} · {data['state']}"]
    if data.get("reason"):
        lines.append(data["reason"])
    if data["reports"]:
        lines.extend([
            "",
            "| Источник | Статус | Причина | Запрос | Проверено | Найдено | Добавлено | "
            "Время МСК | Повтор с МСК | Подробности |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ])
    remaining = SOURCES.copy() if source == "ALL" else {source}
    for row in data["reports"]:
        if (
            not isinstance(row, dict) or row.keys() - FIELDS or row["source"] not in remaining
            or row["status"] not in {"COMPLETED", "SKIPPED", "FAILED", "QUEUED"}
            or row["reason"] not in REASONS
            or (row["attempted"] is not None and type(row["attempted"]) is not bool)
        ):
            raise ValueError
        remaining.remove(row["source"])
        cells = [
            row["source"], row["status"], row["reason"],
            {True: "Да", False: "Нет", None: "—"}[row["attempted"]],
            *(_count(row.get(key)) for key in COUNTS), _time(row["recorded_at"]),
            _time(row["retry_at"]) if row.get("retry_at") is not None else "—", _details(row),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if any(row["status"] == "QUEUED" for row in data["reports"]):
        lines.append("\nSearXNG в очереди. Запрос выполнится автоматически. Повторный запуск не нужен.")
    return "\n".join(lines)


if __name__ == "__main__":
    try:
        print(summary(sys.stdin.buffer.read(MAX_BYTES + 1), os.environ["SOURCE"], os.environ["EXECUTE"]))
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        sys.exit("::error::Unexpected source report. Output withheld.")
