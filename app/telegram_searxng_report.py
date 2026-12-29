"""Read one saved SearXNG attempt as inert text outside the customer workspace."""

import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    CustomerAccountService,
)
from app.customer_funnel import CustomerProjectAccessError, CustomerProjectNotFoundError
from app.runtime_store import get_runtime_store
from app.telegram_searxng_history import ATTEMPTS
from app.telegram_searxng_operator import RUN_ID, read_attempts

router = APIRouter(include_in_schema=False)
_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "Vary": "Cookie",
}
_REASONS = {
    "RESERVED": "Добавлено в резерв", "KNOWN": "Уже в базе", "IN_RESERVE": "Уже в резерве",
    "RESTRICTED": "Действует ограничение", "RESERVE_FULL": "Резерв заполнен",
    "DUPLICATE": "Повтор адреса", "LIMIT": "Достигнут лимит отбора",
    "PRIVATE": "Закрытая ссылка или приглашение", "BOT": "Ссылка на бота", "SERVICE": "Служебная страница",
    "INVALID": "Неподдерживаемый адрес", "NOT_TELEGRAM": "Ссылка вне Telegram",
    "NO_PUBLIC_LINK": "Публичная ссылка Telegram не извлечена",
}
_SNIPPET_CHECK = {
    "PUBLIC_LINK": "распознана",
    "NONE": "не распознана",
    "MISSING": "нет описания",
    "TOO_LONG": "описание длиннее лимита WEB",
}


def _msk(stamp):
    moscow = datetime.fromisoformat(stamp).astimezone(timezone(timedelta(hours=3)))
    return moscow.strftime("%d.%m.%Y %H:%M:%S МСК")


def _render(entry):
    mode = "Плановый запрос" if entry["mode"] == "scheduled" else "Ручной запрос"
    if entry.get("run_id"):
        mode += f' №{entry["run_id"]}'
    lines = [
        f'SearXNG · {mode} · {_msk(entry["started_at"])}',
        f'{entry["engine"]} · {entry["language"]} · {entry["surface"]} · {entry["query_kind"]}',
        f'Фраза · {entry.get("query", "нет данных")}',
        f'Итог · {entry["status"]} · HTTP {entry.get("http_status", "—")} · {_msk(entry["recorded_at"])}',
    ]
    if entry.get("detail"):
        lines.append(f'Причина · {entry["detail"]}')
    for field, label in (
        ("engine_retry_at", "Пауза поисковика до"), ("service_retry_at", "Пауза SearXNG до"),
        ("next_attempt_at", "Повтор по расчёту на момент запроса"),
    ):
        if entry.get(field):
            lines.append(f'{label} · {_msk(entry[field])}')
    lines.append(
        f'Результатов · {entry.get("result_count", "—")}   '
        f'Уникальных адресов Telegram · {entry.get("found_count", "—")}   '
        f'Добавлено в резерв · {entry.get("reserved_count", "—")}'
    )
    if entry.get("results"):
        lines.append("Адреса показаны без параметров и фрагментов. Закрытые ссылки скрыты.")
        external = [
            hit for hit in entry["results"]
            if any(d["reason"] == "NOT_TELEGRAM" for d in hit["decisions"])
        ]
        if entry["query_kind"] != "WEB" and external:
            eligible = sum(hit.get("snippet_check") == "PUBLIC_LINK" for hit in external)
            checked = sum(hit.get("snippet_check") in ("PUBLIC_LINK", "NONE") for hit in external)
            lines.append(
                f"Внешних позиций в разборе · {len(external)}. Описаний проверено · {checked}. "
                f"С публичной ссылкой · {eligible if checked else '—'}."
            )
            lines.append("Для site:t.me в отборе участвует адрес страницы. Ссылки в описании не отбираются.")
    if entry.get("truncated"):
        lines.append("Часть выдачи или решений не сохранилась.")
    if "results" not in entry:
        lines.append("Подробности выдачи недоступны.")
    for item in entry.get("results", []):
        lines.extend(["", f'{item["rank"]}. {item.get("title", "—")}', f'   URL · {item.get("url", "—")}'])
        lines.append(f'   Описание · {item.get("snippet", "—")}')
        if "snippet_check" in item or any(d["reason"] == "NOT_TELEGRAM" for d in item["decisions"]):
            check = _SNIPPET_CHECK.get(item.get("snippet_check"), "нет данных")
            lines.append(f"   Публичная ссылка в описании по правилам WEB · {check}")
        if item.get("redirect_hint"):
            lines.append("   Возможна переадресация. Конечный адрес не проверялся.")
        if item.get("shortened"):
            lines.append("   Текст сокращён.")
        if not item["decisions"]:
            lines.append("   Причина отбора не сохранилась.")
        for decision in item["decisions"]:
            reason, url = decision["reason"], decision.get("url")
            label = f'   {_REASONS[reason]} ({reason})'
            lines.append(f"{label} · {url}" if url and url != item.get("url") else label)
    return "\n".join(lines) + "\n"


@router.get("/operator/diagnostics/searxng")
def report(request: Request) -> PlainTextResponse:
    settings, store = get_settings(), get_runtime_store()
    owner = settings.workspace_llm_cost_operator_account_id
    unavailable = PlainTextResponse("Отчёт недоступен.", 404, headers=_HEADERS)
    if str(settings.workspace_llm_cost_project_id) != pilot._PROJECT_ID or not isinstance(owner, UUID):
        return unavailable
    try:
        project = CustomerAccountService(store).read_project_for_session(
            session_token=request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE),
            project_id=settings.workspace_llm_cost_project_id,
        )
    except CustomerAccountAuthenticationError:
        return PlainTextResponse("Войдите в Partizan.", 401, headers=_HEADERS)
    except (CustomerProjectNotFoundError, CustomerProjectAccessError):
        return unavailable
    if project["customer_account_id"] != str(owner):
        return unavailable

    params = request.query_params
    run_id, mode, offset = params.get("run_id"), params.get("mode"), params.get("offset", "0")
    if (
        set(params) - {"run_id", "mode", "offset"} or len(params.multi_items()) != len(params)
        or mode not in (None, "manual", "scheduled")
        or (run_id is not None and (mode == "scheduled" or not RUN_ID.fullmatch(run_id)))
        or not re.fullmatch("0|[1-9][0-9]?", offset) or int(offset) >= ATTEMPTS
    ):
        return PlainTextResponse("Проверьте параметры отчёта.", 400, headers=_HEADERS)
    attempts = [
        entry for entry in read_attempts(store, owner=owner)
        if (not run_id or entry.get("run_id") == run_id) and (not mode or entry["mode"] == mode)
    ]
    if int(offset) >= len(attempts):
        return unavailable
    return PlainTextResponse(_render(attempts[int(offset)]), headers=_HEADERS)
