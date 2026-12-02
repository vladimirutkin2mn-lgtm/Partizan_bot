"""Optional Telegram group/channel acquisition via project-specific bot-owned invite links."""

import hashlib
import hmac
import json
import re
import secrets
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel

from app.config import get_settings
from app.customer_account_routes import _project_access, _session_cookie
from app.runtime_store import get_runtime_store

router = APIRouter(tags=["customer-results"])
BASE = "/customer/workspace/{project_id}/results-connection/telegram-membership"
CHALLENGES = "results_tg_challenges"
REQUESTS = "results_tg_chat_requests"
BINDINGS = "results_tg_bindings"
INVITES = "results_tg_invite_index"


class ChallengeInput(BaseModel):
    asset_type: Literal["group", "channel"]


class LinkInput(BaseModel):
    source: Literal["telegram", "meta", "other"]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _username() -> str | None:
    settings = get_settings()
    username = settings.results_telegram_bot_username.strip().lstrip("@")
    if (
        settings.results_telegram_bot_token
        and settings.results_telegram_webhook_secret
        and re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", settings.results_telegram_bot_token.get_secret_value())
        and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", settings.results_telegram_webhook_secret.get_secret_value())
        and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,28}bot", username, re.I)
    ):
        return username
    return None


def _require_bot() -> str:
    username = _username()
    if not username:
        raise HTTPException(503, "Telegram membership measurement is not configured.")
    return username


class TelegramDenied(Exception):
    """Telegram permanently declined this particular operation."""


def _telegram(method: str, **params):
    token = get_settings().results_telegram_bot_token.get_secret_value()
    req = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(req, timeout=8) as response:
            envelope = json.load(response)
    except HTTPError as exc:
        if exc.code in (400, 403):
            raise TelegramDenied from None
        raise HTTPException(503, "Telegram is temporarily unavailable.") from None
    except (URLError, TimeoutError, ValueError, OSError):
        raise HTTPException(503, "Telegram is temporarily unavailable.") from None
    if not envelope.get("ok"):
        raise HTTPException(503, "Telegram could not complete this operation.")
    return envelope["result"]


def _links_ns(project: str) -> str:
    return f"results_tg_links_{project}"


def _joins_ns(project: str) -> str:
    return f"results_tg_joins_{project}"


def verified_invite_for_source(project_id: UUID, asset_type: str, username: str, source: str) -> str | None:
    """Return a previously created source link for exactly the selected public destination."""
    if not _username():
        return None
    store = get_runtime_store()
    binding = store.get(BINDINGS, str(project_id)) or {}
    kind = {"supergroup": "group", "group": "group", "channel": "channel"}.get(binding.get("type"))
    handle = username.removeprefix("@").lower()
    if not handle or kind != asset_type.lower() or handle != (binding.get("username") or "").lower():
        return None
    link = store.get(_links_ns(str(project_id)), source.lower()) or {}
    invite = link.get("invite_url") or ""
    if link.get("source") == source.lower() and re.fullmatch(r"https://t\.me/\+[A-Za-z0-9_-]+", invite):
        return invite
    return None


def _status(project: str) -> dict:
    store = get_runtime_store()
    binding = store.get(BINDINGS, project) or {}
    joins = store.list_namespace(_joins_ns(project))
    counts = Counter(join["source"] for join in joins)
    links = store.list_namespace(_links_ns(project))
    return {
        "available": bool(_username()),
        "bot_username": _username(),
        "chat_title": binding.get("title"),
        "chat_type": binding.get("type"),
        "links": [dict(link, joins=counts[link["source"]]) for link in links],
        "last_join_at": max((row["occurred_at"] for row in joins), default=None),
    }


@router.get(BASE)
def membership_status(
    project_id: UUID, response: Response, session_token: Annotated[str | None, Depends(_session_cookie)]
):
    _project_access(session_token, project_id)
    response.headers["Cache-Control"] = "no-store"
    return _status(str(project_id))


@router.post(f"{BASE}/challenge")
def issue_challenge(
    project_id: UUID,
    payload: ChallengeInput,
    response: Response,
    session_token: Annotated[str | None, Depends(_session_cookie)],
):
    _project_access(session_token, project_id)
    username = _require_bot()
    response.headers["Cache-Control"] = "no-store"
    nonce = secrets.token_urlsafe(24)
    expires = (_now() + timedelta(minutes=15)).isoformat()
    get_runtime_store().put(
        CHALLENGES,
        _digest(nonce),
        {
            "project": str(project_id),
            "kind": payload.asset_type,
            "expires": expires,
            "request_id": secrets.randbelow(2**31 - 1) + 1,
        },
    )
    return {
        "bot_username": username,
        "connect_url": f"https://t.me/{username}?start=m_{nonce}",
        "expires_at": expires,
    }


@router.post(f"{BASE}/links")
def source_link(
    project_id: UUID,
    payload: LinkInput,
    response: Response,
    session_token: Annotated[str | None, Depends(_session_cookie)],
):
    _project_access(session_token, project_id)
    _require_bot()
    response.headers["Cache-Control"] = "no-store"
    project = str(project_id)
    store = get_runtime_store()
    binding = store.get(BINDINGS, project)
    if not binding:
        raise HTTPException(409, "Connect the Telegram group or channel first.")
    namespace = _links_ns(project)
    canonical = store.get(namespace, payload.source)
    if not canonical:
        try:
            created = _telegram(
                "createChatInviteLink", chat_id=binding["id"], name=f"Partizan {payload.source}"
            )
        except TelegramDenied:
            raise HTTPException(409, "Grant the measurement bot permission to invite members.") from None
        candidate = {"source": payload.source, "invite_url": created["invite_link"]}
        # Index before exposing the invite to concurrent reads of this project.
        # Webhook ingestion also checks that the indexed link won the source reservation.
        store.put_if_absent(
            INVITES, _digest(candidate["invite_url"]), {"project": project, "source": payload.source}
        )
        store.put_if_absent(namespace, payload.source, candidate)
        canonical = store.get(namespace, payload.source)
        if canonical != candidate:
            # Concurrent requests can create a spare link. Only the canonical link is ever returned.
            try:
                _telegram("revokeChatInviteLink", chat_id=binding["id"], invite_link=candidate["invite_url"])
            except (TelegramDenied, HTTPException):
                pass
    store.put_if_absent(
        INVITES, _digest(canonical["invite_url"]), {"project": project, "source": payload.source}
    )
    return _status(project)


def _active_challenge(key: str) -> dict | None:
    challenge = get_runtime_store().get(CHALLENGES, key)
    if challenge and _now() < datetime.fromisoformat(challenge["expires"]):
        return challenge
    return None


def _send(actor: int, text: str, markup: dict) -> None:
    try:
        _telegram("sendMessage", chat_id=actor, text=text, reply_markup=markup)
    except TelegramDenied:
        # A user can block the bot between the initiating action and the response.
        return


def _choose_chat(nonce: str, actor: int) -> None:
    store = get_runtime_store()
    key = _digest(nonce)
    challenge = _active_challenge(key)
    if not challenge or challenge.get("completed"):
        return
    actor_key = _digest(f"{key}:{actor}")
    if "actor" not in challenge:
        store.compare_and_swap(CHALLENGES, key, challenge, {**challenge, "actor": actor_key})
        challenge = store.get(CHALLENGES, key)
    if challenge["actor"] != actor_key:
        return
    request_id = challenge["request_id"]
    request_key = _digest(f"{actor}:{request_id}")
    store.put_if_absent(REQUESTS, request_key, {"challenge": key})
    if store.get(REQUESTS, request_key)["challenge"] != key:
        return
    kind = challenge["kind"]
    _send(
        actor,
        f"Choose the {kind} you manage to connect its results to Partizan.",
        {
            "keyboard": [
                [
                    {
                        "text": f"Choose {kind}",
                        "request_chat": {
                            "request_id": request_id,
                            "chat_is_channel": kind == "channel",
                            "bot_is_member": True,
                        },
                    }
                ]
            ],
            "resize_keyboard": True,
            "one_time_keyboard": True,
        },
    )


def _can_invite(member: dict) -> bool:
    return member.get("status") == "creator" or (
        member.get("status") == "administrator" and member.get("can_invite_users") is True
    )


def _bind_shared(actor: int, shared: dict) -> None:
    store = get_runtime_store()
    request_id, chat_id = shared.get("request_id"), shared.get("chat_id")
    if type(request_id) is not int or type(chat_id) is not int:
        return
    request = store.get(REQUESTS, _digest(f"{actor}:{request_id}"))
    if not request:
        return
    key = request["challenge"]
    challenge = _active_challenge(key)
    if not challenge or challenge.get("actor") != _digest(f"{key}:{actor}") or challenge.get("completed"):
        return
    bot_id = int(get_settings().results_telegram_bot_token.get_secret_value().split(":", 1)[0])
    try:
        chat = _telegram("getChat", chat_id=chat_id)
        actor_member = _telegram("getChatMember", chat_id=chat_id, user_id=actor)
        bot_member = _telegram("getChatMember", chat_id=chat_id, user_id=bot_id)
    except TelegramDenied:
        chat, actor_member, bot_member = {}, {}, {}
    types = ("channel",) if challenge["kind"] == "channel" else ("group", "supergroup")
    if (
        chat.get("type") not in types
        or chat.get("id") != chat_id
        or not _can_invite(actor_member)
        or not _can_invite(bot_member)
    ):
        _send(
            actor,
            "You and the measurement bot need permission to invite members. "
            "Grant the permission, then reopen the connection link.",
            {"remove_keyboard": True},
        )
        return
    project = challenge["project"]
    store.put_if_absent(
        BINDINGS,
        project,
        {
            "id": chat_id,
            "type": chat["type"],
            "title": chat.get("title", ""),
            "username": chat.get("username"),
            "member_salt": secrets.token_hex(32),
        },
    )
    binding = store.get(BINDINGS, project)
    if binding["id"] == chat_id:
        text = "Connected. Return to Partizan to create an invite link for each traffic source."
    else:
        text = "This project is already connected to a different Telegram chat."
    _send(actor, text, {"remove_keyboard": True})
    store.compare_and_swap(CHALLENGES, key, challenge, {**challenge, "completed": True})


def _process_message(message: dict) -> None:
    actor, chat = message.get("from", {}), message.get("chat", {})
    actor_id = actor.get("id")
    if type(actor_id) is not int or actor.get("is_bot") or chat.get("type") != "private":
        return
    if actor_id != chat.get("id"):
        return
    start = re.fullmatch(r"/start m_([A-Za-z0-9_-]{32})", message.get("text", ""))
    if start:
        _choose_chat(start[1], actor_id)
    elif isinstance(message.get("chat_shared"), dict):
        _bind_shared(actor_id, message["chat_shared"])


def _member(member: dict) -> bool:
    return member.get("status") in ("member", "administrator", "creator") or (
        member.get("status") == "restricted" and member.get("is_member") is True
    )


def _record_join(update: dict) -> None:
    old, new = update.get("old_chat_member", {}), update.get("new_chat_member", {})
    user = new.get("user", {})
    if not old.get("status") or _member(old) or not _member(new) or user.get("is_bot") is not False:
        return
    person, chat_id, timestamp = user.get("id"), update.get("chat", {}).get("id"), update.get("date")
    if type(person) is not int or old.get("user", {}).get("id") != person or type(timestamp) is not int:
        return
    url = (update.get("invite_link") or {}).get("invite_link")
    if not isinstance(url, str):
        return
    store = get_runtime_store()
    invite = store.get(INVITES, _digest(url))
    if not invite:
        return
    project, source = invite["project"], invite["source"]
    binding = store.get(BINDINGS, project)
    link = store.get(_links_ns(project), source)
    if not binding or binding["id"] != chat_id or not link or link["invite_url"] != url:
        return
    person_key = hmac.new(bytes.fromhex(binding["member_salt"]), str(person).encode(), "sha256").hexdigest()
    store.put_if_absent(
        _joins_ns(project),
        person_key,
        {
            "source": source,
            "occurred_at": datetime.fromtimestamp(timestamp, UTC).isoformat(),
        },
    )


@router.post("/webhooks/results-telegram-membership")
def membership_update(
    payload: dict,
    secret: Annotated[str | None, Header(alias="X-Telegram-Bot-Api-Secret-Token")] = None,
):
    _require_bot()
    expected = get_settings().results_telegram_webhook_secret.get_secret_value()
    if not secret or not hmac.compare_digest(secret.encode(), expected.encode()):
        raise HTTPException(403, "Invalid Telegram webhook secret.")
    if isinstance(payload.get("message"), dict):
        _process_message(payload["message"])
    elif isinstance(payload.get("chat_member"), dict):
        _record_join(payload["chat_member"])
    return {"ok": True}
