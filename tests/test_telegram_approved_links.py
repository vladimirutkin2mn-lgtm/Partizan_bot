"""An operator supplies permitted public links, never contact or post data."""

import json
import sys
from uuid import uuid4

import pytest
from test_telegram_catalog_import import FakeInspector, _icp, _product

from app import telegram_catalog_import as catalog
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory

SOURCE = "approved-links"


def link(name, kind="channel"):
    return {"url": f"https://t.me/{name}", "type": kind}


def parse(*rows):
    return catalog.parse_public_catalog({"rows": list(rows)}, source=SOURCE)


def test_only_explicit_community_links_are_accepted():
    invalid = [
        "share", "JOINCHAT", "auction", "oauth", "addlist", "proxy", "boost", "login",
        "helloBot", "+private", "joinchat/invite", "s/books", "books/1", "books/", "books?",
        "books?start=secret", "books#here", "books\n", "booKs", "no__double", "trailing_", "a" * 33,
    ]
    rows = parse(
        *(link(item) for item in invalid),
        *(dict(url=url, type="channel") for url in (
            "@books", "http://t.me/books", "https://t.me.evil.org/books", "https://name@t.me/books",
            "https://example.org/?url=https://t.me/books", ["https://t.me/books"],
        )),
        link("someone", "user"), link("other", {}), {"username": "books", "type": "channel"},
        {**link("hidden"), "members": ["sensitive"]}, {**link("extra"), "description": "sensitive"},
        link("Book_Club"), link("book_club"), link("Science", "group"), None,
    )
    assert rows == [
        {"handle": "book_club", "kind": "CHANNEL", "url": "https://t.me/book_club"},
        {"handle": "science", "kind": "GROUP", "url": "https://t.me/science"},
    ]
    for payload in ([], {"results": []}, {"rows": [], "users": []}, {"rows": [link("books")] * 201}):
        with pytest.raises(ValueError):
            catalog.parse_public_catalog(payload, source=SOURCE)


def test_cli_preview_is_offline_and_only_reports_counts(tmp_path, monkeypatch, capsys):
    product = uuid4()
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"rows": [link("Books"), link("BOOKS"), link("+secret")]}))
    monkeypatch.setattr(sys, "argv", [
        "catalog", "--source", SOURCE, "--file", str(path), "--product-id", str(product),
    ])
    monkeypatch.setattr(catalog, "get_runtime_store", lambda: pytest.fail("preview opened storage"))
    catalog.main()
    assert json.loads(capsys.readouterr().out) == {
        "mode": "DRY_RUN", "source": SOURCE, "product_id": str(product),
        "candidate_count": 1, "registry_mutations": 0,
    }


def test_cli_never_reports_memory_only_changes_as_persisted(tmp_path, monkeypatch, capsys):
    store, product = MemoryRuntimeStateStore(), uuid4()
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"rows": [link("Books")]}))
    monkeypatch.setattr(sys, "argv", [
        "catalog", "--source", SOURCE, "--file", str(path), "--product-id", str(product), "--commit",
    ])
    monkeypatch.setattr(catalog, "get_runtime_store", lambda: store)
    with pytest.raises(SystemExit) as exc:
        catalog.main()
    assert exc.value.code == 2
    assert "persistent" in capsys.readouterr().err
    assert not TelegramCommunityRegistry(store).list_for_product(product)


def test_commit_preserves_known_and_restricted_handles_and_stages_only_research_leads():
    store, product, project = MemoryRuntimeStateStore(), uuid4(), uuid4()
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    TelegramCommunityRestrictionMemory(store).remember(project, "NOACCESS", reason="WRITE_FORBIDDEN")
    registry = TelegramCommunityRegistry(store)
    registry.upsert(
        product_id=product, canonical_key="telegram:123:community", title="Saved", kind="GROUP",
        url="https://t.me/knownhandle", metadata={
            "handle": "knownhandle", "telegram_entity_id": 123, "native_research_status": "VERIFIED",
            "audience_decision": "REJECTED",
        },
    )
    before, = registry.list_for_product(product)
    rows = parse(link("knownhandle"), link("NoAccess"), link("newchat", "group"), link("newclub"))
    args = dict(store=store, product_id=product, source=SOURCE, communities=rows, commit=True)
    decisions = {}
    result = catalog.import_public_catalog(**args, max_imports=1, decisions=decisions)
    assert result["registry_mutations"] == 1
    assert decisions == {
        "knownhandle": "KNOWN", "noaccess": "RESTRICTED", "newchat": "RESERVED", "newclub": "LIMIT",
    }
    assert catalog.import_public_catalog(**args)["registry_mutations"] == 1
    assert catalog.import_public_catalog(**args)["registry_mutations"] == 0
    saved = {row["metadata"]["handle"]: row for row in registry.list_for_product(product)}
    assert saved.keys() == {"knownhandle", "newchat", "newclub"}
    assert saved["knownhandle"] == before
    assert saved["newchat"]["kind"] == "GROUP" and saved["newclub"]["kind"] == "CHANNEL"
    for handle in ("newchat", "newclub"):
        meta = registry.hydrate_metadata(saved[handle])
        assert meta["catalog_source"] == SOURCE
        assert meta["native_research_status"] == "NOT_CHECKED"
        assert meta["audience_decision"] == "UNKNOWN"
        assert meta["actionability"] == "RESEARCH_ONLY"
        assert not meta["publisher_permission_verified"] and not meta["action_target_url"]
    assert catalog.import_public_catalog(**{**args, "product_id": uuid4()})["registry_mutations"] == 4


def test_direct_import_rechecks_shape_before_commit():
    store, product = MemoryRuntimeStateStore(), uuid4()
    row, = parse(link("books"))
    forged = [
        {**row, "handle": "othername"}, {**row, "description": "private"},
        {**row, "url": "https://t.me/+private"}, {**row, "kind": "USER"},
    ]
    with pytest.raises(ValueError):
        catalog.import_public_catalog(
            store=store, product_id=product, source=SOURCE, communities=[row, *forged], commit=True,
        )
    assert not TelegramCommunityRegistry(store).list_for_product(product)


@pytest.mark.asyncio
async def test_import_reaches_native_inspection_without_granting_audience_fit():
    store, product = MemoryRuntimeStateStore(), _product()
    rows = parse(link("CameraClub", "group"), link("cameraclub", "group"), link("+private"))
    catalog.import_public_catalog(
        store=store, product_id=product.id, source=SOURCE, communities=rows, commit=True,
    )
    native = FakeInspector(related=False)
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=native, store=store)
    candidate, = await adapter.refresh_registered(product, [_icp()])
    assert native.calls == [("cameraclub",)]
    assert candidate.metadata["native_research_status"] == "VERIFIED"
    assert candidate.metadata["community_fit_pass"] is False
    assert candidate.metadata["actionability"] == "RESEARCH_ONLY"
    assert not candidate.metadata["action_target_url"]
