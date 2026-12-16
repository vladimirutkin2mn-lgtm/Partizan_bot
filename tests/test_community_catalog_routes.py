from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import community_catalog_routes as routes
from app.community_catalog import (
    CommunityCatalog,
    CommunityIdentity,
    FactAttributes,
    FitAssessment,
    FitContext,
)
from app.community_targets import AccountIdentity, CommunityTargets, TargetCandidate
from app.config import Settings, get_settings
from app.main import app
from app.operator_auth import OPERATOR_KEY_HEADER
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_decisions import audience_fingerprint


@pytest.fixture
def api(monkeypatch):
    store = MemoryRuntimeStateStore()
    settings = Settings(community_catalog_preview_enabled=True, operator_api_key="test-key",
                        operator_auth_required=False)
    project_id, product_id, segment_id = (str(uuid4()) for _ in range(3))
    product = {"id": product_id, "name": "synthetic", "status": "CONFIRMED"}
    segment = {"id": segment_id, "product_id": product_id, "title": "synthetic segment"}
    store.put("customer_acquisition_projects", project_id, {"id": project_id, "product_id": product_id})
    store.put("product_intake", product_id, {"product": product})
    store.put("icp_generation", product_id, {"product_id": product_id,
              "product_revision_id": product_revision(product), "icps": [segment]})
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: store)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    with TestClient(app) as client:
        yield client, store, settings, project_id, product, segment


def _url(project_id, action):
    return f"/v1/operator/community-catalog/{project_id}/{action}"


HEADERS = {OPERATOR_KEY_HEADER: "test-key"}


def _payload(segment):
    return {"segment_id": segment["id"], "method": "human_v1",
            "native_account_ids": [1001, 1002], "candidates": [
                {"peer_id": 456789, "kind": "CHANNEL", "peer_type": "CHANNEL",
                 "format": "COMMENT", "post_id": 123456}
            ]}


def test_disabled_or_unauthenticated_reads_no_data(api, monkeypatch):
    client, _, settings, project_id, _, segment = api
    monkeypatch.setattr(routes, "get_runtime_store", lambda: pytest.fail("must not open store"))
    url = _url(project_id, "preview")
    response = client.post(url, json={"anything": "private"})
    assert response.status_code == 401
    assert response.headers["Cache-Control"].startswith("no-store")
    settings.community_catalog_preview_enabled = False
    assert client.post(url, json=_payload(segment), headers=HEADERS).status_code == 503
    settings.operator_api_key = None
    assert client.get(_url(project_id, "coverage"), headers=HEADERS).status_code == 503


def test_request_validation_and_size_are_redacted(api):
    client, store, _, project_id, _, segment = api
    before = deepcopy(store._payloads)
    payload = _payload(segment)
    payload["secret"] = "source-content-must-not-echo"
    url = _url(project_id, "preview")
    response = client.post(url, json=payload, headers=HEADERS)
    assert response.status_code == 422
    assert "source-content" not in response.text
    assert response.headers["Cache-Control"].startswith("no-store")
    assert client.post(url, content=b"x" * (96 * 1024 + 1), headers=HEADERS).status_code == 413
    payload = _payload(segment)
    payload["native_account_ids"] = [1001, 1001]
    assert client.post(url, json=payload, headers=HEADERS).status_code == 422
    assert store._payloads == before


def test_read_only_aggregate_coverage_and_preview(api):
    client, store, _, project_id, product, segment = api
    now = datetime.now(UTC) - timedelta(seconds=1)
    catalog = CommunityCatalog(store)
    identity = CommunityIdentity(456789, "CHANNEL", "CHANNEL")
    catalog.set_permission("synthetic_source", source_revision="v1", source_kind="SYNTHETIC",
        scope="GLOBAL", purposes=("STORE", "REUSE"), basis_id="fixture",
        expires_at=now + timedelta(days=5), expected_revision=0, now=now)
    facts = catalog.put_facts(identity, project_id=project_id, source_id="synthetic_source",
        source_revision="v1", attributes=FactAttributes(languages=("en",)), method="fixture",
        verified_at=now, expires_at=now + timedelta(days=1), expected_revision=0, now=now)
    context = FitContext(project_id, product["id"], product_revision(product), segment["id"],
                         audience_fingerprint([segment]), identity, facts.revision)
    catalog.record_fit(context, method="human_v1", assessment=FitAssessment("CONFIRMED", "manual_review"),
                       manual=True, ttl=timedelta(days=1), expected_revision=0, now=now)
    targets = CommunityTargets(store)
    for account in (1001, 1002):
        targets.record_access(AccountIdentity(account), TargetCandidate(identity, "COMMENT", 123456),
            read_state="ALLOWED", write_state="ALLOWED", checked_at=now,
            expires_at=now + timedelta(hours=1), expected_revision=0)
    before = deepcopy(store._payloads)
    result = client.get(_url(project_id, "coverage"), headers=HEADERS)
    assert result.status_code == 200, result.text
    assert result.json()["legacy_rows_auto_migrated"] == 0
    assert result.json()["registry_rows"] == 0
    response = client.post(_url(project_id, "preview"), json=_payload(segment), headers=HEADERS)
    assert response.status_code == 200, response.text
    data = response.json()
    keys = ("primary", "secondary", "intersection", "union", "added")
    assert tuple(data[key] for key in keys) == (1, 1, 1, 1, 0)
    assert data["cached"] == data["confirmed"] == 1
    assert data["evaluated"] == data["paid_searches"] == 0
    assert data["execution_authorized"] is False
    assert store._payloads == before
    for private in (project_id, product["id"], segment["id"], "456789", "123456", "1001",
                    "synthetic_source"):
        assert private not in response.text and private not in result.text


def test_project_scope_and_current_product_segment_are_server_resolved(api):
    client, store, _, project_id, product, segment = api
    url = _url(project_id, "preview")
    response = client.post(url, json={**_payload(segment), "segment_id": str(uuid4())}, headers=HEADERS)
    assert response.status_code == 409
    store.put("product_intake", product["id"], {"product": {**product, "description": "changed"}})
    stale = client.post(url, json=_payload(segment), headers=HEADERS)
    assert stale.json()["detail"]["code"] == "AUDIENCE_REVISION_STALE"
    other = str(uuid4())
    store.put("customer_acquisition_projects", other, {"id": other, "product_id": product["id"]})
    assert client.get(_url(project_id, "coverage"), headers=HEADERS).status_code == 409
    assert client.post(url, json=_payload(segment), headers=HEADERS).status_code == 409
    store.put("customer_acquisition_projects", project_id, {"id": project_id, "product_id": product["id"],
              "deleted_at": "2026-12-01"})
    assert client.get(_url(project_id, "coverage"), headers=HEADERS).status_code == 404
    assert client.get(_url(str(uuid4()), "coverage"), headers=HEADERS).status_code == 404

def test_snapshot_change_returns_retryable_conflict(api, monkeypatch):
    client, store, _, project_id, _, segment = api

    def changed(*args, **kwargs):
        raise ValueError("CATALOG_SNAPSHOT_CHANGED")

    monkeypatch.setattr(routes, "plan_catalog", changed)
    before = deepcopy(store._payloads)
    response = client.post(_url(project_id, "preview"), json=_payload(segment), headers=HEADERS)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CATALOG_SNAPSHOT_CHANGED"
    assert store._payloads == before
