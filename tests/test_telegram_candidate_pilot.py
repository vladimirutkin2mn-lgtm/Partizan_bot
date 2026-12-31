"""Synthetic batch through the private form, guarded registry, then the ordinary inspector."""

import hashlib
import json
import re
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_autonomous_opportunity_refresh import _mandate
from test_telegram_catalog_import import FakeInspector, _icp, _product
from test_telegram_search_requests import bind_search_owner

from app import telegram_candidate_pilot as form
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import Settings
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_publisher_access import TelegramPublisherAccessGate

ORIGIN = "https://pilot.example"
HEADERS = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
NAMES = ["bookclub", "camclub", "photoclub", "readclub", "teamclub"]
LINKS = "\n".join("https://t.me/" + name for name in NAMES)


@pytest.fixture
def env(monkeypatch):
    store, product, project = MemoryRuntimeStateStore(), _product(), uuid4()
    store.ephemeral = False
    monkeypatch.setattr(form.pilot, "_PROJECT_ID", str(project))
    monkeypatch.setattr(form.pilot, "_PRODUCT_ID", str(product.id))
    store.put(
        form.CUSTOMER_PROJECT_NAMESPACE,
        str(project),
        {
            "id": str(project),
            "status": "RESEARCH_READY",
            "product_id": str(product.id),
            "channel_preferences": {"TELEGRAM": "AUTO"},
            "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        },
    )
    owner = UUID(bind_search_owner(store, project)["customer_account_id"])
    key = f"{owner}:{project}"
    namespace = form.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE
    store.put(
        namespace,
        key,
        {
            **store.get(namespace, key),
            "project_id": str(project),
            "account_id": str(owner),
        },
    )
    stamp = datetime.now(UTC).isoformat()
    store.put(
        "customer_telegram_connection",
        str(project),
        {
            "project_id": str(project),
            "status": "ACTIVE",
            "telegram_user_id": 101,
            "connected_at": stamp,
        },
    )
    store.put(
        "customer_telegram_automation_authorization",
        str(project),
        {
            "project_id": str(project),
            "status": "ENABLED",
            "authorized_at": stamp,
        },
    )
    store.put(
        "growth_mandate",
        str(product.id),
        {
            **_mandate().model_dump(mode="json"),
            "product_id": str(product.id),
        },
    )
    settings = Settings(
        workspace_llm_cost_project_id=project,
        workspace_llm_cost_operator_account_id=owner,
        partizan_public_base_url=ORIGIN,
        runtime_storage="database",
        partizan_release_sha="a" * 40,
    )
    raw = json.dumps([["CHANNEL", name] for name in NAMES], separators=(",", ":"))
    monkeypatch.setattr(form, "BATCH", hashlib.sha256(raw.encode()).hexdigest())
    monkeypatch.setattr(form, "get_runtime_store", lambda: store)
    monkeypatch.setattr(form, "get_settings", lambda: settings)
    monkeypatch.setattr(form, "runtime_advisory_lock", lambda *_: nullcontext(True))
    app = FastAPI()
    app.include_router(form.router)
    client = TestClient(app, base_url=ORIGIN)
    token = CustomerAccountService(store)._create_session(owner)
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
    return SimpleNamespace(
        client=client,
        store=store,
        project=project,
        product=product,
        settings=settings,
        owner=owner,
        post=lambda **kw: client.post(form.PATH, headers=HEADERS, data={"links": LINKS, **kw}),
        registry=TelegramCommunityRegistry(store),
    )


def preview(env):
    response = env.post()
    assert response.status_code == 200 and "Добавить на проверку" in response.text, response.text
    fields = dict(re.findall('name="(stamp|proof)" value="([^"]+)"', response.text))
    assert set(fields) == {"stamp", "proof"}
    assert 'type="checkbox" name="confirm" value="yes" required' in response.text
    return {**fields, "confirm": "yes"}


async def test_read_only_preview_skips_known_and_restricted_then_reaches_inspector(env):
    registry, product, store = env.registry, env.product, env.store
    registry.upsert(
        product_id=product.id,
        canonical_key="telegram:11:community",
        title="Unrelated",
        url="https://t.me/bookclub",
        kind="CHANNEL",
        metadata={"handle": "bookclub", "audience_decision": "REJECTED", "telegram_entity_id": 11},
    )
    TelegramCommunityRestrictionMemory(store).remember(env.project, "camclub", reason="WRITE_FORBIDDEN")
    before = deepcopy(store._payloads)
    response = env.client.get(form.PATH)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert form.PATH not in env.client.get("/openapi.json").json()["paths"]
    data = preview(env)
    assert env.post().text.count("пропускаем") == 2
    assert store._payloads == before
    result = env.post(**data)
    assert result.status_code == 200 and "<b>3</b>" in result.text
    assert all(store._payloads[key] == value for key, value in before.items())
    rows = registry.list_for_product(product.id)
    assert len(rows) == 4
    added = [r for r in rows if r["metadata"]["handle"] != "bookclub"]
    for row in added:
        meta = registry.hydrate_metadata(row)
        assert meta["catalog_source"] == "approved-links" and meta["actionability"] == "RESEARCH_ONLY"
        assert not meta.get("action_target_url") and not meta.get("publisher_permission_verified")
        assert meta["audience_decision"] == "UNKNOWN" and meta["native_research_status"] == "NOT_CHECKED"
    after = deepcopy(store._payloads)
    assert env.post(**data).text == env.client.get(form.PATH).text == result.text
    assert after == store._payloads
    native = FakeInspector(related=False)

    class Preflight:
        async def check_community(self, project, handle):
            assert project == env.project
            status = "READY" if handle == "photoclub" else "PRECHECK_FAILED"
            return TelegramOpportunityPreflightResult(status=status, handle=handle)

        async def check_target(self, project, url, mode):
            assert project == env.project
            return TelegramOpportunityPreflightResult(status="PRECHECK_FAILED")

    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native,
        store=store,
        publisher_access_gate=TelegramPublisherAccessGate(store, Preflight()),
    )
    await adapter.refresh_registered(product, [_icp()])
    assert native.calls == [("photoclub",)]
    assert not any(r["metadata"].get("action_target_url") for r in registry.list_for_product(product.id))


@pytest.mark.parametrize(
    "bad",
    [
        LINKS.replace("teamclub", "othername"),
        LINKS.replace("teamclub", "bookclub"),
        LINKS + "\nhttps://t.me/other",
        LINKS.replace("camclub", "camclub/23"),
        LINKS.replace("camclub", "<script>"),
        LINKS.replace("camclub", "+private"),
    ],
)
def test_only_reviewed_batch_and_never_echo_untrusted_content(env, bad):
    response = env.post(links=bad)
    assert response.status_code == 400 and "bookclub" not in response.text and "<script>" not in response.text
    assert not env.registry.list_for_product(env.product.id)


def test_private_origin_encoding_and_size(env):
    client = env.client
    for headers in (
        {},
        {**HEADERS, "Origin": "https://other.example"},
        {**HEADERS, "Sec-Fetch-Site": "cross-site"},
    ):
        assert client.post(form.PATH, headers=headers, data={"links": LINKS}).status_code == 404
    assert client.post(form.PATH, headers=HEADERS, json={"links": LINKS}).status_code == 404
    assert env.post(links="x" * 5000).status_code == 413
    assert env.post(links=[LINKS, LINKS]).status_code == 400
    assert client.get(form.PATH + "?write=true").status_code == 404
    client.cookies.clear()
    assert env.post().status_code == client.get(form.PATH).status_code == 404


@pytest.mark.parametrize("reason", ["operator", "project", "product", "paused", "grant", "ab", "storage"])
def test_gate_checked_again_at_commit(env, reason):
    fields = preview(env)
    project = str(env.project)
    if reason == "operator":
        env.settings.workspace_llm_cost_operator_account_id = uuid4()
    elif reason == "project":
        env.settings.workspace_llm_cost_project_id = uuid4()
    elif reason == "product":
        env.store.put(
            form.CUSTOMER_PROJECT_NAMESPACE,
            project,
            {
                **env.store.get(form.CUSTOMER_PROJECT_NAMESPACE, project),
                "product_id": str(uuid4()),
            },
        )
    elif reason == "paused":
        env.store.put("customer_telegram_automation_authorization", project, {"status": "PAUSED"})
    elif reason == "grant":
        env.store.delete(form.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{env.owner}:{project}")
    elif reason == "ab":
        env.store.put(form.ab.CONTROL, project, {"unreadable": True})
    else:
        env.store.ephemeral = True
    assert env.post(**fields).status_code == 404
    assert not env.registry.list_for_product(env.product.id)


def test_preview_bound_to_release_session_expiry_lock_and_verdict(env, monkeypatch):
    fields = preview(env)
    assert env.post(**{**fields, "stamp": "1"}).status_code == 409
    assert env.post(**{**fields, "proof": "0" * 64}).status_code == 409
    env.settings.partizan_release_sha = "b" * 40
    assert env.post(**fields).status_code == 409
    fields = preview(env)
    token = CustomerAccountService(env.store)._create_session(env.owner)
    env.client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
    assert env.post(**fields).status_code == 409
    fields = preview(env)
    TelegramCommunityRestrictionMemory(env.store).remember(env.project, "camclub", reason="WRITE_FORBIDDEN")
    assert env.post(**fields).status_code == 409
    fields = preview(env)
    monkeypatch.setattr(form, "runtime_advisory_lock", lambda *_: nullcontext(False))
    assert env.post(**fields).status_code == 409
    assert not env.registry.list_for_product(env.product.id)


@pytest.mark.parametrize("mode", ["logout", "restriction", "duplicate"])
def test_concurrent_change_rolls_back_entire_batch_and_receipt(env, monkeypatch, mode):
    fields = preview(env)
    insert = env.store.insert_snapshots

    def race(rows, *, expected):
        if mode == "logout":
            env.store.clear_namespace(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE)
        elif mode == "restriction":
            TelegramCommunityRestrictionMemory(env.store).remember(
                env.project, "teamclub", reason="WRITE_FORBIDDEN"
            )
        else:
            assert insert([rows[-2]])
        return insert(rows, expected=expected)

    monkeypatch.setattr(env.store, "insert_snapshots", race)
    assert env.post(**fields).status_code == 409
    assert not env.registry.list_for_product(env.product.id)
    assert not env.store.list_namespace(form.RECEIPTS)


@pytest.mark.parametrize(
    ("namespace", "delta"),
    [
        (form.CUSTOMER_PROJECT_NAMESPACE, {"status": "INACTIVE"}),
        (form.CUSTOMER_PROJECT_NAMESPACE, {"status": None}),
        (form.CUSTOMER_PROJECT_NAMESPACE, {"status": "PREVIEW"}),
        (form.CUSTOMER_PROJECT_NAMESPACE, {"channel_publisher_modes": {}}),
        ("customer_telegram_connection", {"project_id": str(uuid4())}),
        ("customer_telegram_connection", {"telegram_user_id": None}),
        ("customer_telegram_connection", {"telegram_user_id": True}),
        ("customer_telegram_connection", {"connected_at": "2100-01-01T00:00:00Z"}),
        ("customer_telegram_automation_authorization", {"project_id": str(uuid4())}),
    ],
)
def test_no_preview_without_a_valid_active_sender(env, namespace, delta):
    key = str(env.project)
    env.store.put(namespace, key, {**(env.store.get(namespace, key) or {}), **delta})
    assert env.client.get(form.PATH).status_code == env.post().status_code == 404
    assert not env.registry.list_for_product(env.product.id)


def test_double_click_without_independent_confirmation_never_imports(env):
    fields = preview(env)
    fields.pop("confirm", None)
    assert env.post(**fields).status_code == 400
    assert env.post(**fields, confirm="no").status_code == 400
    assert not env.registry.list_for_product(env.product.id)
    assert not env.store.list_namespace(form.RECEIPTS)
