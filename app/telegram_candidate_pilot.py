"""Owner preview and single-use staging of one reviewed pilot batch. No Telegram calls."""

import hashlib
import hmac
import json
import re
from base64 import b64encode
from datetime import UTC, datetime
from html import escape
from time import monotonic
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from app import telegram_search_ab as ab
from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_NAMESPACE,
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CUSTOMER_ACCOUNT_SESSION_NAMESPACE,
    CustomerAccountAuthenticationError,
    CustomerAccountService,
)
from app.customer_funnel import (
    CUSTOMER_PROJECT_NAMESPACE,
    CustomerProjectAccessError,
    CustomerProjectNotFoundError,
)
from app.customer_telegram_activity import timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.db import get_sync_session_factory
from app.runtime_store import get_runtime_store
from app.telegram_catalog_import import catalog_metadata, parse_public_catalog
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)
from app.telegram_community_restrictions import (
    TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE,
    TelegramCommunityRestrictionMemory,
)
from app.telegram_production_diagnostics import ReadOnlySnapshotStore
from app.telegram_search_requests import SEARCH_LOCK, TelegramSearchRequests
from app.telegram_searxng_client import public_handle

router = APIRouter(include_in_schema=False)
PATH = "/operator/telegram-candidates"
RECEIPTS = "telegram_reviewed_import_receipt"
# Commitment to the entire ordered set of normalized (kind, handle) pairs, not an access credential.
BATCH = "bbcdb8ad5684c4928acb9d605295bc80fcb3e0c6132534833c8392ffd5ef68b3"
_STYLE = """
body{max-width:38rem;margin:7vh auto;padding:0 1rem;color:#192f36;font:1rem/1.55 system-ui}
h1{font-size:1.5rem;line-height:1.25}li{margin:.6rem 0;overflow-wrap:anywhere}
textarea{box-sizing:border-box;width:100%;padding:.7rem;margin:.6rem 0;font:1rem/1.6 monospace}
button{padding:.8rem 1rem;border:none;background:#145754;color:white;font:inherit;border-radius:.45rem}
small{color:#425e64}button{cursor:pointer}label{display:block}form p{margin:1.25rem 0}
input{width:1.15rem;height:1.15rem}
"""
_STYLE_HASH = b64encode(hashlib.sha256(_STYLE.encode()).digest()).decode()
_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
        f"style-src 'sha256-{_STYLE_HASH}'"
    ),
    "Vary": "Cookie",
}


def _page(content, status=200):
    return HTMLResponse(
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>Проверка каналов</title><style>{_STYLE}</style><main>{content}</main></html>',
        status_code=status, headers=_HEADERS,
    )


def _batch(text):
    urls = text.strip().splitlines()
    if len(urls) != 5:
        raise ValueError
    items = parse_public_catalog(
        {"rows": [{"url": url.strip(), "type": "channel"} for url in urls]}, source="approved-links",
    )
    items.sort(key=lambda row: row["handle"])
    data = json.dumps([(row["kind"], row["handle"]) for row in items], separators=(",", ":"))
    if len(items) != 5 or not hmac.compare_digest(hashlib.sha256(data.encode()).hexdigest(), BATCH):
        raise ValueError
    return items


def _scope(store, settings, session, now):
    owner = settings.workspace_llm_cost_operator_account_id
    project, product = pilot._PROJECT_ID, pilot._PRODUCT_ID
    if (not session or not owner or str(settings.workspace_llm_cost_project_id) != project
            or store.ephemeral or settings.runtime_storage != "database"
            or not re.fullmatch("[0-9a-f]{40}", settings.partizan_release_sha)):
        raise PermissionError
    service = CustomerAccountService(store)
    keys = [
        (CUSTOMER_ACCOUNT_SESSION_NAMESPACE, service._session_key(session)),
        (CUSTOMER_ACCOUNT_NAMESPACE, str(owner)),
        (CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{project}"),
        (CUSTOMER_PROJECT_NAMESPACE, project),
        ("customer_telegram_connection", project),
        ("customer_telegram_automation_authorization", project),
        ("growth_mandate", product),
        (ab.CONTROL, project),
    ]
    guards = {key: store.get(*key) for key in keys}
    bound = service.read_project_for_session(session_token=session, project_id=UUID(project))
    sender = guards["customer_telegram_connection", project] or {}
    grant = guards["customer_telegram_automation_authorization", project] or {}
    connected, authorized = timestamp(sender.get("connected_at")), timestamp(grant.get("authorized_at"))
    if (bound.get("status") not in {"UNLOCKED", "RESEARCH_READY"}
            or (bound.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED"
            or sender.get("project_id") != project or sender.get("status") != "ACTIVE"
            or type(sender.get("telegram_user_id")) is not int or sender["telegram_user_id"] <= 0
            or not connected or connected > now
            or grant.get("project_id") != project or grant.get("status") != "ENABLED"
            or not authorized or authorized > now):
        raise PermissionError
    if (bound.get("customer_account_id") != str(owner) or bound.get("product_id") != product
            or pilot.resolve_pilot_owner(store) != owner
            or not TelegramSearchRequests(store).discovery_allowed(UUID(project), UUID(product), now=now)
            or not ab.separate_probe_allowed(store, project, now)
            or any(store.get(*key) != expected for key, expected in guards.items())):
        raise PermissionError
    return guards


def _plan(store, items, guards, now):
    registry = TelegramCommunityRegistry(store)
    project, product = pilot._PROJECT_ID, pilot._PRODUCT_ID
    restrictions = TelegramCommunityRestrictionMemory(store)
    account = restrictions.account_key(UUID(project))
    rows, states = [], []
    for item in items:
        handle = item["handle"]
        base = f"{project}:{handle}"
        for key in ([base, f"{base}:{account}"] if account else [base]):
            guards[TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, key] = store.get(
                TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, key,
            )
        if restrictions.get(UUID(project), handle) is not None:
            state = "ограничение, пропускаем"
        else:
            pair = registry.research_rows_if_new(
                product_id=product, handle=handle, title=handle, kind=item["kind"],
                metadata=catalog_metadata(item, "approved-links", now.isoformat()),
            )
            if not pair:
                state = "уже в реестре, пропускаем"
            else:
                rows.extend(pair)
                state = "на проверку"
        states.append((handle, state))
    return states, rows


def _proof(session, release, issued, guards, states):
    # Bind the review to this session, release, live grants, restrictions and exact disposition.
    material = json.dumps(
        [PATH, BATCH, release, issued, sorted(guards.items()), states], sort_keys=True, ensure_ascii=True,
    )
    return hmac.digest(session.encode(), material.encode(), "sha256").hex()


def _result(receipt):
    if type(receipt.get("added")) is not int or not 1 <= receipt["added"] <= 5:
        return _page("Не удалось прочитать квитанцию. Не повторяйте операцию.", 503)
    return _page(
        f'<h1>FemDom · сверка завершена</h1><p>Добавлено на проверку: <b>{receipt["added"]}</b> из 5.</p>'
        '<p>Это результат сохранённой операции. Повторная загрузка исключена. '
        'Аудиторию и доступ проверит штатный поиск.</p>'
        f'<a href="/workspace?project={pilot._PROJECT_ID}#/strategy">Посмотреть сообщества FemDom</a>'
    )


def _process(store, settings, session, fields):
    now = datetime.now(UTC)
    guards = _scope(store, settings, session, now)
    receipt_key = f"{pilot._PRODUCT_ID}:{BATCH}"
    prior = store.get(RECEIPTS, receipt_key)
    if prior is not None:
        return _result(prior)
    if fields is None:
        return _page(
            '<small>Partizan · FemDom</small><h1>Проверка пяти каналов</h1>'
            '<p>Сверка с реестром не меняет данные. Принимается только согласованный список.</p>'
            '<form method="post" autocomplete="off"><label for="links">Пять ссылок https://t.me/, '
            'по одной в строке</label><textarea id="links" name="links" rows="6" '
            'required maxlength="500" spellcheck="false"></textarea>'
            '<button>Сверить с реестром</button></form>'
        )
    items = _batch(fields["links"])
    states, rows = _plan(store, items, guards, now)
    release = settings.partizan_release_sha
    stamp = int(now.timestamp())
    if "proof" not in fields:
        summary = "".join(f"<li>@{handle} — {state}</li>" for handle, state in states)
        page = f"<h1>FemDom · предварительная сверка</h1><ul>{summary}</ul><p>Записей пока не добавлено.</p>"
        if rows:
            links = escape("\n".join(item["url"] for item in items))
            proof = _proof(session, release, stamp, guards, states)
            page += (
                '<p>Только постановка в очередь. Поиск, вступление и отправка сейчас не запускаются. '
                'Последующая оценка может использовать текущий бюджет проекта.</p>'
                '<form method="post" autocomplete="off">'
                f'<textarea name="links" hidden>{links}</textarea>'
                f'<input type="hidden" name="stamp" value="{stamp}">'
                f'<input type="hidden" name="proof" value="{proof}">'
                '<p><label><input type="checkbox" name="confirm" value="yes" required> '
                'Подтверждаю добавление новых каналов в очередь FemDom</label></p>'
                f'<button>Добавить на проверку ({len(rows) // 2})</button></form>'
                f'<p><small>Подтверждение действует 10 минут · версия {release[:8]}</small></p>'
            )
        return _page(page)
    issued = int(fields["stamp"])
    if (not rows or not 0 <= stamp - issued < 600
            or not hmac.compare_digest(fields["proof"], _proof(session, release, issued, guards, states))):
        return _page("Сверка устарела. Проверьте список заново.", 409)
    receipt = {"added": len(rows) // 2, "at": now.isoformat(), "release": release}
    rows.append((RECEIPTS, receipt_key, receipt))
    if not store.insert_snapshots(rows, expected=guards):
        return _page("Данные изменились. Откройте страницу заново и проверьте результат.", 409)
    return _result(receipt)


def _handle(settings, session, fields):
    store = get_runtime_store()
    if fields and "proof" in fields:
        _scope(store, settings, session, datetime.now(UTC))
        with runtime_advisory_lock(store, SEARCH_LOCK, pilot._PRODUCT_ID) as acquired:
            if not acquired:
                return _page("Сейчас идёт поиск. Повторите сверку после его завершения.", 409)
            return _process(store, settings, session, fields)
    return _process(store, settings, session, fields)


@router.api_route(PATH, methods=["GET", "POST"])
async def candidates(request: Request):
    try:
        settings = get_settings()
        session = request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE)
        origin = settings.partizan_public_base_url or ""
        if not session or request.query_params or not origin.startswith("https://"):
            raise PermissionError
        fields = None
        if request.method == "POST":
            headers = request.headers
            if (headers.getlist("origin") != [origin] or headers.get("sec-fetch-site") != "same-origin"
                    or headers.get("content-type") != "application/x-www-form-urlencoded"):
                raise PermissionError
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 4096:
                    return _page("Список слишком большой.", 413)
                body.extend(chunk)
            pairs = parse_qsl(
                body.decode("ascii"), strict_parsing=True, max_num_fields=4,
                errors="strict", keep_blank_values=True,
            )
            fields = dict(pairs)
            if len(fields) != len(pairs) or set(fields) not in (
                {"links"}, {"links", "stamp", "proof", "confirm"},
            ):
                raise ValueError
            if "proof" in fields and fields["confirm"] != "yes":
                raise ValueError
        return await run_in_threadpool(_handle, settings, session, fields)
    except (CustomerAccountAuthenticationError, CustomerProjectNotFoundError,
            CustomerProjectAccessError, PermissionError):
        return _page("Страница недоступна.", 404)
    except (UnicodeError, ValueError):
        return _page("Проверьте состав согласованного списка и формат ссылок.", 400)
    except Exception:
        return _page(
            'Не удалось подтвердить результат. Не повторяйте добавление. '
            f'<a href="{PATH}">Проверить квитанцию</a>', 503,
        )


# Isolated read-only comparison of the reviewed Tavily batch. The original
# five-channel staging route, its guards and single-use receipt are unchanged.
COMPARE_PATH = PATH + "/compare"
COMPARE_BATCH = "87be5f64088eae4fc9411cb18f6101c7eb23b5036c07672a3479c7a6824676c2"
_COMPARE_COUNT = 44
_COMPARE_NAMESPACES = frozenset({
    CUSTOMER_ACCOUNT_NAMESPACE,
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_NAMESPACE,
    CUSTOMER_PROJECT_NAMESPACE,
    "customer_telegram_connection",
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE,
})


class _CompareStore:
    """Get-only facade within one bounded read-only database transaction."""

    def __init__(self, snapshot):
        self._snapshot = snapshot
        self._deadline = monotonic() + 25

    def get(self, namespace, key):
        if namespace not in _COMPARE_NAMESPACES or monotonic() >= self._deadline:
            raise RuntimeError("Comparison unavailable")
        row = self._snapshot.get(namespace, key)
        if row is not None:
            if not isinstance(row, dict):
                raise RuntimeError("Comparison unavailable")
            # Reject corrupt/mis-scoped index pointers rather than disclose a
            # foreign row or count an unrelated identity in this product.
            if namespace == TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE:
                self._check_registry_row(key, row)
            elif namespace == TELEGRAM_COMMUNITY_ALIAS_NAMESPACE:
                prefix = pilot._PRODUCT_ID + ":"
                alias = row.get("alias")
                registry_id = row.get("registry_id")
                if (str(row.get("product_id")) != pilot._PRODUCT_ID
                        or not isinstance(alias, str) or key != prefix + alias
                        or not isinstance(registry_id, str) or not registry_id.startswith(prefix)):
                    raise RuntimeError("Comparison unavailable")
                target = self.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, registry_id)
                if not target or alias not in TelegramCommunityRegistry._aliases(target):
                    raise RuntimeError("Comparison unavailable")
            elif namespace == TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE:
                prefix = pilot._PROJECT_ID + ":"
                handle = row.get("community_handle")
                if (str(row.get("project_id")) != pilot._PROJECT_ID or not isinstance(handle, str)
                        or (key != prefix + handle
                            and key != prefix + handle + ":" + str(row.get("publisher_account_key")))):
                    raise RuntimeError("Comparison unavailable")
        return row

    @staticmethod
    def _check_registry_row(key, row):
        if (str(row.get("product_id")) != pilot._PRODUCT_ID
                or row.get("id") != key or not key.startswith(pilot._PRODUCT_ID + ":")
                or key not in TelegramCommunityRegistry._storage_keys_for_aliases(
                    pilot._PRODUCT_ID, TelegramCommunityRegistry._aliases(row),
                )):
            raise RuntimeError("Comparison unavailable")


def _compare_batch(raw):
    # The browser encodes newlines as CRLF. No URL, wrapper, whitespace around
    # a handle, duplicate, private invite, or non-canonical variant is accepted.
    handles = raw.replace("\r\n", "\n").removesuffix("\n").split("\n")
    if (len(handles) != _COMPARE_COUNT or len(set(handles)) != _COMPARE_COUNT
            or any(public_handle("https://t.me/" + h) != h for h in handles)):
        raise ValueError("Invalid comparison batch")
    ordered = sorted(handles)
    encoded = json.dumps(ordered, separators=(",", ":"))
    if not hmac.compare_digest(hashlib.sha256(encoded.encode()).hexdigest(), COMPARE_BATCH):
        raise ValueError("Invalid comparison batch")
    return ordered


def _compare_settings(settings):
    origin = settings.partizan_public_base_url or ""
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment
            or not settings.workspace_llm_cost_operator_account_id
            or str(settings.workspace_llm_cost_project_id) != pilot._PROJECT_ID
            or settings.runtime_storage != "database"
            or not re.fullmatch("[0-9a-f]{40}", settings.partizan_release_sha)):
        raise PermissionError
    return origin, parsed.netloc


def _compare_scope(store, settings, session):
    owner = settings.workspace_llm_cost_operator_account_id
    service = CustomerAccountService(store)
    session_row = store.get(CUSTOMER_ACCOUNT_SESSION_NAMESPACE, service._session_key(session)) or {}
    if str(session_row.get("account_id")) != str(owner):
        raise PermissionError
    bound = service.read_project_for_session(
        session_token=session, project_id=UUID(pilot._PROJECT_ID),
    )
    if (str(bound.get("customer_account_id")) != str(owner)
            or str(bound.get("product_id")) != pilot._PRODUCT_ID
            or pilot.resolve_pilot_owner(store) != owner):
        raise PermissionError


def _compare_process(store, settings, session, raw_batch):
    _compare_scope(store, settings, session)
    if raw_batch is None:
        return _page(
            '<small>Partizan · FemDom</small><h1>Сверка 44 адресов</h1>'
            '<p>Только чтение сохранённого реестра и ограничений. '
            'Никаких новых проверок Telegram, расходов или записей.</p>'
            f'<form method="post" action="{COMPARE_PATH}" autocomplete="off">'
            '<label for="handles">44 согласованных публичных имени без @, по одному в строке</label>'
            '<textarea id="handles" name="handles" rows="12" required maxlength="1600" '
            'spellcheck="false"></textarea><button>Сверить с реестром</button></form>'
        )

    try:
        handles = _compare_batch(raw_batch)
    except ValueError:
        return _page("Проверьте согласованный список из 44 имён.", 400)
    registry = TelegramCommunityRegistry(store)
    restrictions = TelegramCommunityRestrictionMemory(store)
    project = UUID(pilot._PROJECT_ID)
    sender = store.get("customer_telegram_connection", str(project)) or {}
    connected_at = timestamp(sender.get("connected_at"))
    sender_valid = (
        str(sender.get("project_id")) == str(project) and sender.get("status") == "ACTIVE"
        and type(sender.get("telegram_user_id")) is int and sender["telegram_user_id"] > 0
        and connected_at is not None and connected_at <= datetime.now(UTC)
        and restrictions.account_key(project) is not None
    )
    counts = {"KNOWN_INDEX": 0, "NOT_FOUND_BY_INDEX": 0, "RESTRICTION_RECORDED": 0,
              "RESTRICTION_SCOPE_UNKNOWN": 0, "NO_MATCHED_RESTRICTION": 0}
    rows = []
    for index, handle in enumerate(handles, 1):
        known = registry.knows_public_handle(pilot._PRODUCT_ID, handle)
        index_state = "KNOWN_INDEX" if known else "NOT_FOUND_BY_INDEX"
        restriction_state = "RESTRICTION_SCOPE_UNKNOWN"
        if sender_valid:
            record = restrictions.get(project, handle)
            if record is None:
                restriction_state = "NO_MATCHED_RESTRICTION"
            elif not record.get("account_scope_unverified"):
                restriction_state = "RESTRICTION_RECORDED"
        counts[index_state] += 1
        counts[restriction_state] += 1
        rows.append(f"<tr><td>{index}</td><td>{index_state}</td><td>{restriction_state}</td></tr>")

    summary = "".join(f"<li>{state}: {count}</li>" for state, count in counts.items())
    release = settings.partizan_release_sha[:8]
    reviewed_at = datetime.now(UTC).isoformat(timespec="seconds")
    return _page(
        '<h1>FemDom · сверка только чтением</h1>'
        f'<p>Версия {release} · {reviewed_at}</p><ul>{summary}</ul>'
        '<p>Отсутствие имени в индексе не доказывает новизну сообщества. '
        'Отсутствие записи ограничения не доказывает право писать. '
        'Аудитория, активность и пригодность новых кандидатов не проверялись.</p>'
        '<p>Номера строк относятся к отсортированному списку из 44 имён.</p>'
        '<table><thead><tr><th>№</th><th>Индекс</th><th>Ограничение</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _compare_handle(settings, session, raw_batch):
    from sqlalchemy import text

    # As in telegram_production_diagnostics: no provider calls, no shared
    # runtime-store writer, no lock or transaction commit.
    _compare_settings(settings)
    with get_sync_session_factory()() as db:
        try:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout = '5s'"))
            return _compare_process(_CompareStore(ReadOnlySnapshotStore(db)), settings, session, raw_batch)
        finally:
            db.rollback()


@router.api_route(COMPARE_PATH, methods=["GET", "POST"])
async def compare_candidates(request: Request):
    try:
        settings = get_settings()
        origin, host = _compare_settings(settings)
        session = request.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE)
        headers = request.headers
        if (not session or request.scope.get("query_string")
                or headers.getlist("host") != [host]
                or headers.getlist("origin") not in ([], [origin])
                or headers.get("sec-fetch-site") not in (None, "none", "same-origin")):
            raise PermissionError
        raw_batch = None
        if request.method == "POST":
            if (headers.getlist("origin") != [origin]
                    or headers.getlist("sec-fetch-site") != ["same-origin"]
                    or headers.getlist("content-type") != ["application/x-www-form-urlencoded"]):
                raise PermissionError
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 4096:
                    return _page("Список слишком большой.", 413)
                body.extend(chunk)
            try:
                encoded = body.decode("ascii")
                if re.search(r"%(?![0-9a-fA-F]{2})", encoded):
                    raise ValueError
                pairs = parse_qsl(
                    encoded, strict_parsing=True, max_num_fields=1,
                    errors="strict", keep_blank_values=True,
                )
                if len(pairs) != 1 or pairs[0][0] != "handles":
                    raise ValueError
                raw_batch = pairs[0][1]
            except (UnicodeError, ValueError):
                return _page("Проверьте согласованный список из 44 имён.", 400)
        return await run_in_threadpool(_compare_handle, settings, session, raw_batch)
    except (CustomerAccountAuthenticationError, CustomerProjectNotFoundError,
            CustomerProjectAccessError, PermissionError):
        return _page("Страница недоступна.", 404)
    except Exception:
        return _page("Сверка недоступна. Результат не подтверждён.", 503)
