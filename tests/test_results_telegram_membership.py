from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import results_telegram_membership as membership
from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.chat_type = "supergroup"
        self.chat_id = -10012345
        self.actor_allowed = True
        self.bot_allowed = True

    def __call__(self, method, **params):
        self.calls.append((method, params))
        if method == "getChat":
            return {
                "id": self.chat_id,
                "title": "Community",
                "type": self.chat_type,
                "username": "TestCommunity",
            }
        if method == "getChatMember":
            allowed = self.bot_allowed if params["user_id"] == 10 else self.actor_allowed
            return {"status": "administrator", "can_invite_users": allowed}
        if method == "createChatInviteLink":
            return {"invite_link": f"https://t.me/+{uuid4().hex}"}
        return True

    def request_id(self):
        message = next(p for method, p in reversed(self.calls) if method == "sendMessage")
        return message["reply_markup"]["keyboard"][0][0]["request_chat"]["request_id"]


@pytest.fixture
def env(monkeypatch):
    store = MemoryRuntimeStateStore()
    telegram = FakeTelegram()
    settings = Settings(
        results_telegram_bot_username="PartizanResultsBot",
        results_telegram_bot_token="10:abc",
        results_telegram_webhook_secret="secret",
    )
    project = str(uuid4())
    other = str(uuid4())
    app = FastAPI()
    app.include_router(membership.router)

    def access(session, project_id):
        if not session:
            raise HTTPException(401)
        if str(project_id) != (project if session == "mine" else other):
            raise HTTPException(403)

    monkeypatch.setattr(membership, "_project_access", access)
    monkeypatch.setattr(membership, "get_settings", lambda: settings)
    monkeypatch.setattr(membership, "get_runtime_store", lambda: store)
    monkeypatch.setattr(membership, "_telegram", telegram)
    app.dependency_overrides[membership._session_cookie] = lambda: "mine"
    return TestClient(app), project, other, store, telegram, settings


HOOK = "/webhooks/results-telegram-membership"
HEADER = {"X-Telegram-Bot-Api-Secret-Token": "secret"}


def send(client, *, actor=51, **contents):
    message = {"from": {"id": actor, "is_bot": False}, "chat": {"id": actor, "type": "private"}, **contents}
    response = client.post(HOOK, json={"message": message}, headers=HEADER)
    assert response.status_code == 200


def begin(client, project, telegram, kind):
    url = membership.BASE.format(project_id=project)
    response = client.post(url + "/challenge", json={"asset_type": kind})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    start = "/start " + response.json()["connect_url"].split("?start=")[1]
    send(client, text=start)
    return url, start, {"request_id": telegram.request_id(), "chat_id": telegram.chat_id}


def join(link, chat, user=89, old="left", new="member", **extra):
    actor = {"id": user, "is_bot": False}
    return {
        "chat_member": {
            "chat": {"id": chat},
            "date": 1770000000,
            "invite_link": {"invite_link": link},
            "old_chat_member": {"status": old, "user": actor},
            "new_chat_member": {"status": new, "user": actor},
            **extra,
        }
    }


@pytest.mark.parametrize(("kind", "chat_type"), [("group", "supergroup"), ("channel", "channel")])
def test_native_connect_source_distinct_people_and_isolation(env, kind, chat_type):
    client, project, other_project, store, tg, _ = env
    tg.chat_type = chat_type
    url, _, shared = begin(client, project, tg, kind)
    send(client, chat_shared=shared)
    assert client.get(url).json()["chat_type"] == chat_type
    other = membership.BASE.format(project_id=other_project)
    assert client.get(other).status_code == 403
    assert client.post(other + "/links", json={"source": "telegram"}).status_code == 403
    assert client.post(other + "/challenge", json={"asset_type": kind}).status_code == 403
    response = client.post(url + "/links", json={"source": "telegram"}).json()
    tg_link = response["links"][0]["invite_url"]
    assert membership.verified_invite_for_source(project, kind, "@testcommunity", "TELEGRAM") == tg_link
    assert membership.verified_invite_for_source(project, kind, "different", "telegram") is None
    assert membership.verified_invite_for_source(other_project, kind, "TestCommunity", "telegram") is None
    assert client.post(url + "/links", json={"source": "telegram"}).json() == response
    links = client.post(url + "/links", json={"source": "meta"}).json()["links"]
    meta = next(link["invite_url"] for link in links if link["source"] == "meta")
    valid = join(tg_link, tg.chat_id)
    assert client.post(HOOK, json=valid).status_code == 403
    for data in [
        join("https://t.me/+foreign", tg.chat_id),
        join(tg_link, -9),
        join(tg_link, tg.chat_id, old="member"),
        {"chat_join_request": valid["chat_member"]},
        join(tg_link, tg.chat_id, new="restricted"),
    ]:
        assert client.post(HOOK, json=data, headers=HEADER).status_code == 200
    assert client.get(url).json()["last_join_at"] is None
    for event in [valid, valid, join(meta, tg.chat_id), join(meta, tg.chat_id, user=90)]:
        assert client.post(HOOK, json=event, headers=HEADER).status_code == 200
    state = client.get(url).json()
    assert {row["source"]: row["joins"] for row in state["links"]} == {"telegram": 1, "meta": 1}
    assert state["last_join_at"] == datetime.fromtimestamp(1770000000, UTC).isoformat()
    assert all(
        set(row) == {"source", "occurred_at"} for row in store.list_namespace(membership._joins_ns(project))
    )
    # An admin of the same chat with a second project can only see joins via that project's links.
    client.app.dependency_overrides[membership._session_cookie] = lambda: "other"
    _, _, shared = begin(client, other_project, tg, kind)
    send(client, chat_shared=shared)
    own = client.post(other + "/links", json={"source": "telegram"}).json()["links"][0]
    assert own["invite_url"] != tg_link and own["joins"] == 0
    client.post(HOOK, json=join(own["invite_url"], tg.chat_id), headers=HEADER)
    assert client.get(other).json()["links"][0]["joins"] == 1
    assert len(store.list_namespace(membership._joins_ns(project))) == 2


def test_private_challenge_admin_authority_and_expiry(env, monkeypatch):
    client, project, _, _, tg, _ = env
    url, start, shared = begin(client, project, tg, "group")
    send(client, actor=52, text=start)
    send(client, actor=52, chat_shared=shared)
    send(client, chat={"id": -1, "type": "supergroup"}, chat_shared=shared)
    send(client, chat_shared={**shared, "request_id": -1})
    for tg.actor_allowed, tg.bot_allowed, tg.chat_type in [
        (False, True, "group"),
        (True, False, "group"),
        (True, True, "channel"),
    ]:
        send(client, chat_shared=shared)
        assert client.get(url).json()["chat_type"] is None
    assert client.post(url + "/links", json={"source": "telegram"}).status_code == 409
    tg.chat_type = "group"
    future = datetime.now(UTC) + timedelta(hours=1)
    monkeypatch.setattr(membership, "_now", lambda: future)
    send(client, chat_shared=shared)
    assert client.get(url).json()["chat_type"] is None


def test_unconfigured_exposes_manual_status_and_fails_closed(env):
    client, project, _, _, _, settings = env
    settings.results_telegram_bot_token = None
    url = membership.BASE.format(project_id=project)
    state = client.get(url).json()
    assert state == {
        "available": False,
        "bot_username": None,
        "links": [],
        "chat_type": None,
        "chat_title": None,
        "last_join_at": None,
    }
    assert client.post(url + "/challenge", json={"asset_type": "group"}).status_code == 503
    assert client.post(HOOK, json={}, headers=HEADER).status_code == 503
