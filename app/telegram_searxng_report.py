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
from app.telegram_searxng_client import public_handle
from app.telegram_searxng_history import ATTEMPTS
from app.telegram_searxng_operator import GOOGLE_URL_ISSUES, RUN_ID, read_attempts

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
    "CANDIDATE": "Публичная ссылка Telegram",
    "RESERVED": "Добавлено в резерв", "KNOWN": "Уже в базе", "IN_RESERVE": "Уже в резерве",
    "RESTRICTED": "Действует ограничение", "RESERVE_FULL": "Резерв заполнен",
    "DUPLICATE": "Повтор адреса", "LIMIT": "Достигнут лимит отбора",
    "PRIVATE": "Закрытая ссылка или приглашение", "BOT": "Ссылка на бота", "SERVICE": "Служебная страница",
    "INVALID": "Неподдерживаемый адрес", "NOT_TELEGRAM": "Ссылка вне Telegram",
    "NO_PUBLIC_LINK": "Публичная ссылка Telegram не извлечена",
}
_GOOGLE_ORIGINS = {
    "DIRECT": "Прямая ссылка t.me в карточке.",
    "GOOGLE": "Переход Google на t.me через /url.",
    "QUERY": "Парсер извлёк адрес из параметра q другой ссылки. Прямой переход не подтверждён.",
    "MIXED": "Адрес найден в ссылках нескольких типов. Однозначного источника нет.",
}
_GOOGLE_HTML = {
    "OK": "выполнен",
    "TOO_LARGE": "пропущен, страница больше 2 МиБ",
    "LINK_LIMIT": "превышен лимит подсчёта ссылок",
    "PARSE_ERROR": "ошибка чтения страницы",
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


def _trace_lines(trace):
    match = {"SAME": "совпадает", "DIFFERENT": "отличается"}
    if not trace:
        return ["Диагностика Bing · нет данных"]
    correction = {True: "найдены признаки", False: "признаков не найдено"}
    return [
        f"Фраза в ответе SearXNG и план Partizan · {match.get(trace.get('input_q'), 'нет данных')}",
        f"Запрос к Bing и план Partizan · {match.get(trace.get('request_q'), 'нет данных')}",
        f"HTTP Bing · {trace.get('http_status', 'нет данных')}",
        f"Фраза в форме Bing и план Partizan · {match.get(trace.get('page_q'), 'нет данных')}",
        f"Замена запроса · {correction.get(trace.get('correction'), 'нет данных')}",
        f"Ссылки t.me в HTML · {trace.get('html_tme', 'нет данных')}"
        f"   В результатах после разбора · {trace.get('parsed_tme', 'нет данных')}",
    ]


def _google_trace_lines(result):
    if "control" not in result:
        return ["Диагностика запроса и исходной страницы Google не сохранилась."]
    trace = result["trace"]
    match = {"SAME": "совпадает", "DIFFERENT": "отличается"}
    lr = {True: "присутствует", False: "отсутствует"}.get(trace.get("lr_present"), "нет данных")
    return [
        f"HTTP SearXNG · {result.get('http_status', 'нет данных')}   "
        f"HTTP Google · {trace.get('http_status', 'нет данных')}",
        f"Фраза в ответе SearXNG и план Partizan · {match.get(trace.get('input_q'), 'нет данных')}",
        f"Запрос к Google и план Partizan · {match.get(trace.get('request_q'), 'нет данных')}",
        f"Фраза в форме Google и план Partizan · {match.get(trace.get('page_q'), 'нет данных')}",
        f"Язык интерфейса hl · {trace.get('hl', 'нет данных')}   Языковой фильтр lr · {lr}",
        f"Разбор HTML · {_GOOGLE_HTML.get(trace.get('html_status'), 'нет данных о статусе')}",
        f"Ссылки t.me в HTML · {trace.get('html_tme', 'нет данных')}   "
        f"Основные ссылки t.me в карточках · {trace.get('html_card_tme', 'нет данных')}",
        f"После разбора Google · {trace.get('parsed_count', '—')} позиций, "
        f"из них t.me · {trace.get('parsed_tme', 'нет данных')}",
    ]


def _excerpt(item, *, external):
    lines = [f'   URL · {item.get("url", "—")}', f'   Описание · {item.get("snippet", "—")}']
    if "snippet_check" in item or external:
        check = _SNIPPET_CHECK.get(item.get("snippet_check"), "нет данных")
        lines.append(f"   Публичная ссылка в описании по правилам WEB · {check}")
    if item.get("redirect_hint"):
        lines.append("   Возможна переадресация. Конечный адрес не проверялся.")
    if item.get("shortened"):
        lines.append("   Текст сокращён.")
    return lines


def _google_lines(entry):
    key = entry.get("baseline")
    if not key:
        return []
    lines = [f"Код попытки для сравнения с Google · {key}"]
    result = entry.get("google")
    if not result:
        return lines
    bing = {public_handle(row.get("url")) for row in entry["rows"]} - {None}
    return [*lines, *_google_result_lines(result, bing)]


def _google_result_lines(result, bing=None):
    lines = []
    stamp = _msk(result["at"]) if result.get("at") else "время неизвестно"
    status = result["status"]
    lines.extend(["", f"Google · {stamp} · {status}", *_google_trace_lines(result)])
    links = result.get("links", [])
    if status == "COMPLETED":
        google = {public_handle(url) for url in links} - {None}
        unique = f"Уникальные адреса · Google {len(google)}"
        if bing is not None:
            unique = (f"Уникальные адреса · Bing {len(bing)}, Google {len(google)}, "
                      f"только в Google {len(google - bing)}")
        lines.extend([
            f"Google · результатов {len(links)}, позиций с публичной ссылкой {sum(bool(u) for u in links)}",
            unique, "Пригодность не проверялась. Адреса Google не добавлены в резерв.",
        ])
    else:
        if status == "NO_PARSED_RESULTS":
            lines.append("SearXNG не распознал ни одной позиции. Число адресов неизвестно.")
        if status == "UNVERIFIED":
            lines.append("Точный запрос без языкового фильтра не подтверждён.")
        if status == "TRUNCATED":
            lines.append("Показана только доступная часть выдачи.")
        if bing is not None:
            lines.append("Сравнение недоступно. Повтор для этой попытки отключён.")
        elif status == "UNKNOWN":
            lines.append("Исход неизвестен. Повтор заблокирован.")
    positions = result.get("positions")
    origins = result.get("trace", {}).get("origins")
    if positions:
        lines.append("Проверяется адрес страницы. Параметры, контакты и закрытые ссылки скрыты.")
    elif links:
        lines.append("Подробности позиций Google недоступны. Сохранены только публичные ссылки.")
    for rank, url in enumerate(links, 1):
        prefix = f"Google #{rank} · "
        if positions:
            item = positions[rank - 1]
            reason = item["reason"]
            lines.append("")
            lines.append(prefix + item.get("title", "—"))
            lines.extend(_excerpt(item, external=reason == "NOT_TELEGRAM"))
            if reason == "INVALID":
                issue = item.get("url_issue")
                detail = f"{GOOGLE_URL_ISSUES[issue]} ({issue})" if issue else "нет данных"
                lines.append(f"   Детали адреса · {detail}")
            if url:
                source = origins[rank - 1] if origins else None
                lines.append("   Источник адреса · " + _GOOGLE_ORIGINS.get(source, "нет данных"))
            lines.append(f"   {_REASONS[reason]} ({reason})")
        if url and bing is None and not positions:
            lines.append(prefix + url)
        if url and status == "COMPLETED" and bing is not None:
            label = "есть у Bing" if public_handle(url) in bing else "только у Google"
            lines.append(f"   {label}" if positions else f"{prefix}{url} · {label}")
    return lines


def _standalone(store, selection):
    from app.telegram_searxng_google import private_report
    from app.telegram_searxng_operator import RECEIPTS
    from app.telegram_searxng_priority import pending_jobs

    report = private_report(store)
    if not report:
        return None
    ctx, catalog, entries = report
    lines = [
        "Google · выберите одну фразу для GOOGLE_SEARCH",
        "Язык · точный запрос · одноразовый код для google_query",
        "Просмотр не отправляет запрос. Новый запуск требует отдельного разрешения.",
        "",
    ]
    pending = {job["code"]: job for job in pending_jobs(store)
               if job["source"] == "GOOGLE_SEARCH" and job["scope"] == ctx.scope}
    if selection == "queries":
        for row in catalog.values():
            code = row["code"] or "UNKNOWN · повтор заблокирован"
            if code in pending:
                code = f'QUEUED · №{pending[code]["id"]}'
            lines.append(f'{row["language"]} · {row["query"]} · {code}')
    else:
        for code, job in pending.items():
            if job["id"] == selection and any(item["code"] == code for item in catalog.values()):
                return (f"Ручной поиск Google №{selection} · QUEUED\n"
                        f"В очереди. Не раньше {_msk(job['retry_at'])}. Повторный запуск не нужен.")
        receipt = store.get(RECEIPTS, selection) or {}
        if receipt.get("cancelled") == "GOOGLE_SEARCH" and receipt.get("scope") == ctx.scope:
            return f"Ручной поиск Google №{selection} · CANCELLED\nЗапрос не отправлен."
    if selection == "queries":
        lines.extend(["", "Последние запуски · откройте ?google=номер"])
    for row in entries:
        result = row["google"]
        label = f'{row["language"]} · {row["query"]}'
        if selection == result["run_id"]:
            return "\n".join([f"Ручной поиск Google №{selection}", label, *_google_result_lines(result)])
        lines.append(f'{result["run_id"]} · {_msk(result["at"])} · {result["status"]} · {label}')
    return "\n".join(lines) if selection == "queries" else None


def _render(entry):
    mode = "Плановый запрос" if entry["mode"] == "scheduled" else "Ручной запрос"
    if entry.get("run_id"):
        mode += f' №{entry["run_id"]}'
    lines = [
        f'SearXNG · {mode} · {_msk(entry["started_at"])}',
        f'{entry["engine"]} · {entry["language"]} · {entry["surface"]} · {entry["query_kind"]}',
        f'Фраза · {entry.get("query", "нет данных")}',
        f'Итог SearXNG · {entry["status"]} · HTTP {entry.get("http_status", "—")} '
        f'· {_msk(entry["recorded_at"])}',
    ]
    if entry["engine"] == "bing":
        lines.extend(_trace_lines(entry.get("bing_trace")))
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
        lines.extend(["", f'{item["rank"]}. {item.get("title", "—")}'])
        lines.extend(_excerpt(item, external=any(d["reason"] == "NOT_TELEGRAM" for d in item["decisions"])))
        if not item["decisions"]:
            lines.append("   Причина отбора не сохранилась.")
        for decision in item["decisions"]:
            reason, url = decision["reason"], decision.get("url")
            label = f'   {_REASONS[reason]} ({reason})'
            lines.append(f"{label} · {url}" if url and url != item.get("url") else label)
    if entry["engine"] == "bing":
        lines.extend(_google_lines(entry))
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
    if "google" in params:
        selection = params["google"]
        if len(params.multi_items()) != 1 or (selection != "queries" and not RUN_ID.fullmatch(selection)):
            return PlainTextResponse("Проверьте параметры отчёта.", 400, headers=_HEADERS)
        content = _standalone(store, selection)
        return PlainTextResponse(content, headers=_HEADERS) if content else unavailable

    run_id, mode, offset = params.get("run_id"), params.get("mode"), params.get("offset", "0")
    baseline = params.get("baseline")
    if (
        (baseline is not None and (len(params) != 1 or not re.fullmatch("[0-9a-f]{24}", baseline)))
        or set(params) - {"run_id", "mode", "offset", "baseline"} or len(params.multi_items()) != len(params)
        or mode not in (None, "manual", "scheduled")
        or (run_id is not None and (mode == "scheduled" or not RUN_ID.fullmatch(run_id)))
        or not re.fullmatch("0|[1-9][0-9]?", offset) or int(offset) >= ATTEMPTS
    ):
        return PlainTextResponse("Проверьте параметры отчёта.", 400, headers=_HEADERS)
    attempts = [
        entry for entry in read_attempts(store, owner=owner)
        if (not run_id or entry.get("run_id") == run_id) and (not mode or entry["mode"] == mode)
        and (not baseline or entry.get("baseline") == baseline)
    ]
    if int(offset) >= len(attempts):
        return unavailable
    entry = attempts[int(offset)]
    content = _render(entry)
    if (code := entry.get("baseline")) and "google" not in entry:
        from app.telegram_searxng import saved_context
        from app.telegram_searxng_priority import waiting

        ctx = saved_context(store, pilot._PRODUCT_ID, pilot._PROJECT_ID)
        if ctx and (intent := waiting(store, ctx, "GOOGLE_COMPARE", code)):
            if intent["state"] == "QUEUED":
                content += f'Google · QUEUED · не раньше {_msk(intent["retry_at"])}\n'
            else:
                content += "Google · CANCELLED · запрос не отправлен\n"
    return PlainTextResponse(content, headers=_HEADERS)
