"""P9b reads persisted customer-result shapes without a provider or a writer."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_project_growth_snapshot import GuardedStore

from app import project_growth_result_source as source
from app import project_growth_result_source_routes as routes
from app.config import Settings, get_settings
from app.main import app
from app.operator_auth import OPERATOR_KEY_HEADER
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 18, 10, tzinfo=UTC)
START = NOW - timedelta(days=10)
END = NOW - timedelta(days=5)
STAMP = START + timedelta(days=1)
SELECTED = START - timedelta(days=30)
ISSUED = SELECTED + timedelta(days=2)
WINDOW = source.SourceWindow(START, END, 3)
HEADERS = {OPERATOR_KEY_HEADER: "fixture-operator"}


class Fixture:
    def __init__(self, store):
        self.store = store
        self.project, self.product = str(uuid4()), str(uuid4())
        self.revision = uuid4().hex
        self.keys = []
        self.put(source._PROJECTS, self.project, {"id": self.project, "product_id": self.product})
        self.put(
            source._PRODUCTS,
            self.product,
            {"product": {"id": self.product, "status": "CONFIRMED", "name": "private name"}},
        )
        self.put(
            source._SELECTION,
            self.product,
            {
                "project_id": self.project,
                "revision": self.revision,
                "asset_type": "bot",
                "event_type": "BOT_START",
                "selected_at": SELECTED.isoformat(),
            },
        )
        self.put(
            source._KEY,
            self.product,
            {
                "product_id": self.product,
                "created_at": ISSUED.isoformat(),
                "key_digest": "f" * 64,
            },
        )
        self.put(
            source._TEST,
            f"{self.revision}:{ISSUED.isoformat()}",
            {
                "verified_at": (ISSUED + timedelta(minutes=5)).isoformat(),
            },
        )

    def put(self, ns, key, row):
        self.store.put(ns, key, row)
        self.keys.append((ns, key))
        return key

    def experiment(
        self,
        *,
        platform="TELEGRAM",
        level="ACTION",
        stamp=STAMP,
        peer=-727,
        message=11,
        receipt=True,
        product=None,
        metadata=None,
        **receipt_changes,
    ):
        eid, aid = str(uuid4()), str(uuid4())
        self.put(
            source._EXPERIMENTS,
            eid,
            {
                "id": eid,
                "action_id": aid,
                "product_id": product or self.product,
                "attribution_level": level,
                "status": "RUNNING",
                "referral_token": "private-referral-token",
            },
        )
        self.put(
            source._ACTIONS,
            aid,
            {
                "id": aid,
                "experiment_id": eid,
                "platform": platform,
                "action_type": "COMMENT",
                "attribution_level": level,
                "status": "EXECUTED",
                "operational_metadata": metadata or {},
                "content_text": "private publication",
            },
        )
        if receipt:
            self.put(
                source._RECEIPTS,
                aid,
                {
                    "action_id": aid,
                    "outcome": "EXECUTED",
                    "external_reference": f"telegram-client:{peer}:{message}",
                    "published_at": stamp.isoformat(),
                    "created_at": (stamp + timedelta(seconds=1)).isoformat(),
                    "metadata": {
                        "remote_peer_id": peer,
                        "remote_message_id": message,
                        "action_type": "COMMENT",
                    },
                    **receipt_changes,
                },
            )
        return eid, aid

    def event(self, eid, actor, *, at=STAMP + timedelta(hours=1), platform="TELEGRAM", **changes):
        key = str(uuid4())
        return self.put(
            source._EVENTS,
            key,
            {
                "event_id": key,
                "experiment_id": eid,
                "actor_id": actor,
                "event_type": "BOT_START",
                "occurred_at": at.isoformat(),
                "results_received_at": (at + timedelta(minutes=1)).isoformat(),
                "results_key_at": ISSUED.isoformat(),
                "results_revision": self.revision,
                "results_source": platform,
                "attributed_by": "action_id",
                "properties": {},
                **changes,
            },
        )

    def report(self, window=WINDOW):
        return source.read_growth_result_source(self.store, self.project, window, now=NOW)


@pytest.fixture
def f():
    return Fixture(GuardedStore())


def test_existing_source_deduplicates_across_experiments_and_older_windows(f):
    first, _ = f.experiment()
    second, _ = f.experiment(message=12)
    profile, _ = f.experiment(level="PROFILE", message=13)
    other, _ = f.experiment(platform="INSTAGRAM", receipt=False)
    # An earlier observation in another channel suppresses the same actor
    # from a later Telegram action, regardless of experiment or goal/key revision.
    f.event(
        other,
        "old-actor",
        at=START - timedelta(days=2),
        platform="INSTAGRAM",
        results_revision="prior-revision",
    )
    f.event(first, "old-actor")
    f.event(first, "unique-one")
    f.event(second, "unique-one", at=STAMP + timedelta(hours=2))
    f.event(second, "unique-two")
    f.event(profile, "profile-only")
    f.event(other, "instagram-first", platform="INSTAGRAM")
    foreign, _ = f.experiment(product=str(uuid4()), message=99)
    f.event(foreign, "foreign-actor")
    # Events received after the cohort end (still in attribution window)
    # count only for the placement-period candidate measurement.
    late, _ = f.experiment(stamp=END - timedelta(hours=2), message=14)
    f.event(late, "late-actor", at=END + timedelta(hours=2))
    before = deepcopy(f.store._payloads)
    f.store.frozen = True
    report = f.report()
    assert report["source_trust"] == "FIXTURE_ONLY"
    assert report["status"] == "cohort_incomplete" and report["verified_connection"]
    assert report["confirmed_legacy_placements"] == 4
    assert report["observed_first_goal_actors"] == 4
    assert report["observed_first_goal_actors_telegram_community"] == 3
    assert report["action_attributed_candidate_actors"] == 3
    assert report["attribution_window_elapsed"] and not report["cohort_complete"]
    assert report["actual_customers_per_action"] is None
    assert report["proposed_customers_per_action"] is None
    assert report["planning_evidence_approved"] is report["execution_authorized"] is False
    assert f.store._payloads == before
    for private in (
        "unique-one",
        "old-actor",
        "profile-only",
        "foreign-actor",
        first,
        f.project,
        f.product,
        "private-key-digest",
        "private-referral-token",
        "private publication",
    ):
        assert private not in repr(report)


def test_missing_or_unverified_key_and_empty_stream_never_mean_zero_results(f):
    f.experiment()
    empty = f.report()
    assert empty["confirmed_legacy_placements"] == 1
    assert empty["observed_first_goal_actors"] is empty["action_attributed_candidate_actors"] is None
    assert "CLOSED_INVENTORY_WATERMARK_MISSING" in empty["blockers"]
    f.store.delete(source._TEST, f"{f.revision}:{ISSUED.isoformat()}")
    unverified = f.report()
    assert unverified["status"] == "tracking_required"
    assert unverified["confirmed_legacy_placements"] is None
    assert "CURRENT_CONNECTION_TEST_REQUIRED" in unverified["blockers"]
    f.store.delete(source._KEY, f.product)
    assert "CURRENT_EVENT_KEY_REQUIRED" in f.report()["blockers"]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"actor_id": None}, "missing_stable_actor"),
        ({"actor_id": " padded "}, "missing_stable_actor"),
        ({"properties": {"count": 5}}, "aggregate_event"),
        ({"properties": {"synthetic": True}}, "test_or_nonobserved"),
        ({"properties": {"test": True}}, "test_or_nonobserved"),
        ({"properties": {"evidence_kind": "ESTIMATE"}}, "test_or_nonobserved"),
        ({"results_source": "META"}, "unverified_delivery"),
        ({"results_received_at": None}, "unverified_delivery"),
        ({"results_received_at": (NOW + timedelta(days=1)).isoformat()}, "unverified_delivery"),
        ({"event_type": "PAID"}, "other_goal"),
        ({"results_revision": "stale"}, "historical_delivery"),
        ({"results_key_at": SELECTED.isoformat()}, "historical_delivery"),
    ],
)
def test_unsupported_observations_do_not_become_candidate_clients(f, changes, reason):
    eid, _ = f.experiment()
    f.event(eid, "actor", **changes)
    report = f.report()
    assert report["action_attributed_candidate_actors"] is None
    assert report["observed_first_goal_actors"] is None
    assert report["diagnostic_counts"][reason] == 1


def test_profile_referral_and_unresolved_receipt_never_prove_action_attribution(f):
    first, _ = f.experiment(level="PROFILE")
    second, _ = f.experiment(message=12)
    third, _ = f.experiment(message=13, outcome="IN_PROGRESS")
    f.event(first, "profile")
    f.event(second, "referral-only", attributed_by="referral_token")
    f.event(third, "unconfirmed")
    report = f.report()
    assert report["confirmed_legacy_placements"] == 2
    assert report["unresolved_legacy_publications"] == 1
    assert report["observed_first_goal_actors"] == 3
    assert report["action_attributed_candidate_actors"] is None


def test_ambiguous_actors_and_duplicate_receipt_across_windows_excluded(f):
    one, _ = f.experiment()
    two, _ = f.experiment(stamp=START - timedelta(days=3))  # same native peer and message
    three, _ = f.experiment(message=13)
    four, _ = f.experiment(message=14)
    f.event(one, "duplicated-receipt")
    f.event(two, "prior-receipt", at=START - timedelta(days=2))
    f.event(three, "ambiguous")
    f.event(four, "ambiguous")
    report = f.report()
    assert report["confirmed_legacy_placements"] == 2
    assert report["action_attributed_candidate_actors"] is None
    assert report["diagnostic_counts"]["duplicate_native_placement"] == 1
    assert report["diagnostic_counts"]["ambiguous_first_goal_actor"] == 1
    assert "SOURCE_PROVENANCE_RECONCILIATION_REQUIRED" in report["blockers"]


def test_scope_conflict_and_deletion_fail_before_event_reads(f, monkeypatch):
    other = str(uuid4())
    f.put(source._PROJECTS, other, {"id": other, "product_id": f.product})
    original = f.store.list_namespace

    def scoped(ns, *, match=None):
        assert ns != source._EVENTS
        return original(ns, match=match)

    monkeypatch.setattr(f.store, "list_namespace", scoped)
    with pytest.raises(source.ResultSourceError, match="PRODUCT_SCOPE_REQUIRED"):
        f.report()
    f.store.delete(source._PROJECTS, other)
    f.put(source._SCOPES, f.project, {"p6_lifecycle_gate": {"deleted": True}})
    with pytest.raises(source.ResultSourceError, match="PROJECT_NOT_FOUND"):
        f.report()


def test_foreign_action_metadata_cannot_surface_events(f):
    eid, _ = f.experiment(metadata={"customer_project_id": str(uuid4())})
    f.event(eid, "foreign")
    report = f.report()
    assert report["confirmed_legacy_placements"] == 0
    assert report["diagnostic_counts"] == {"invalid_experiment_mapping": 1}
    assert report["observed_first_goal_actors"] is None


def test_unclosed_earlier_event_duplicate_and_window_bounds(f, monkeypatch):
    eid, _ = f.experiment()
    f.event(eid, "first-before-placement", at=STAMP - timedelta(seconds=1))
    f.event(eid, "first-before-placement")
    f.event(eid, "too-late", at=STAMP + timedelta(days=3))
    assert f.report()["action_attributed_candidate_actors"] is None
    with pytest.raises(source.ResultSourceError, match="INVALID_WINDOW"):
        f.report(source.SourceWindow(START.replace(tzinfo=None), END, 3))
    with pytest.raises(source.ResultSourceError, match="INVALID_WINDOW"):
        f.report(source.SourceWindow(START, END, True))
    monkeypatch.setattr(source, "_MAX_EVENTS", 2)
    with pytest.raises(source.ResultSourceError, match="SOURCE_LIMIT_EXCEEDED"):
        f.report()


def test_memory_source_snapshot_change_rejected(f, monkeypatch):
    eid, _ = f.experiment()
    original = f.store.list_namespace
    reads = 0

    def changed(ns, *, match=None):
        nonlocal reads
        if ns == source._EVENTS:
            reads += 1
            if reads == 2:
                f.event(eid, "late-arrival")
        return original(ns, match=match)

    monkeypatch.setattr(f.store, "list_namespace", changed)
    with pytest.raises(source.ResultSourceError, match="SOURCE_SNAPSHOT_CHANGED"):
        f.report()


def test_route_default_off_and_explicit_project_scope(monkeypatch):
    settings = Settings(operator_api_key="fixture-operator", operator_auth_required=False)
    store = MemoryRuntimeStateStore()
    fixture = Fixture(store)
    settings.growth_result_source_project_id = fixture.project
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    url = f"/v1/operator/growth-result-source/{fixture.project}/preview"
    query = {"start": START.isoformat(), "end": END.isoformat(), "attribution_days": 3}
    monkeypatch.setattr(routes, "get_runtime_store", lambda: pytest.fail("unauthorized read"))
    with TestClient(app) as client:
        assert client.get(url, params=query).status_code == 401
        assert client.get(url, headers=HEADERS, params=query).status_code == 503
        settings.growth_result_source_preview_enabled = True
        settings.growth_result_source_project_id = None
        assert client.get(url, headers=HEADERS, params=query).status_code == 503
        settings.growth_result_source_project_id = uuid4()
        assert client.get(url, headers=HEADERS, params=query).status_code == 404
        settings.growth_result_source_project_id = source.UUID(fixture.project)
        invalid = client.get(url, headers=HEADERS, params={**query, "actor_id": "private-input"})
        assert invalid.status_code == 422 and "private-input" not in invalid.text
        monkeypatch.setattr(routes, "get_runtime_store", lambda: store)
        before = deepcopy(store._payloads)
        response = client.get(url, headers=HEADERS, params=query)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"].startswith("no-store")
        assert response.json()["cohort_complete"] is False
        assert fixture.project not in response.text
        assert store._payloads == before
        assert client.post(url, headers=HEADERS, params=query).status_code == 405


def test_route_sanitizes_backend_errors(f, monkeypatch):
    settings = Settings(
        operator_api_key="fixture-operator",
        operator_auth_required=False,
        growth_result_source_preview_enabled=True,
        growth_result_source_project_id=f.project,
    )
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: f.store)

    def unavailable(*args, **kwargs):
        raise RuntimeError("private session secret")

    monkeypatch.setattr(routes, "read_growth_result_source", unavailable)
    with TestClient(app) as client:
        response = client.get(
            f"/v1/operator/growth-result-source/{f.project}/preview",
            headers=HEADERS,
            params={"start": START.isoformat(), "end": END.isoformat(), "attribution_days": 3},
        )
    assert response.status_code == 503 and "private session secret" not in response.text


def test_real_ingestion_route_writes_the_exact_read_adapter_contract(f, monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID

    from app import customer_results_connection as results
    from app import distribution_event_routes as ingestion
    from app.distribution_analytics_service import InMemoryDistributionAnalyticsService
    from app.distribution_event_ingestion import DISTRIBUTION_EVENT_KEY_HEADER, DistributionEventKeyService

    # Exercise the real authentication, delivery provenance and idempotent
    # analytics insert. Only the already-created experiment/action are fixtures.
    key_service = DistributionEventKeyService(f.store)
    issued = key_service.rotate(UUID(f.product))
    selected_at = datetime.now(UTC) - timedelta(minutes=1)
    selection = f.store.get(source._SELECTION, f.product)
    selection["selected_at"] = selected_at.isoformat()
    f.put(source._SELECTION, f.product, selection)
    f.put(
        source._TEST,
        f"{f.revision}:{issued.created_at.isoformat()}",
        {"verified_at": datetime.now(UTC).isoformat()},
    )
    stamp = issued.created_at
    eid, aid = f.experiment(stamp=stamp)
    experiment = SimpleNamespace(
        id=UUID(eid), product_id=UUID(f.product), action_id=UUID(aid), status="RUNNING"
    )
    monkeypatch.setattr(results, "get_runtime_store", lambda: f.store)
    monkeypatch.setattr(ingestion, "distribution_event_key_service", key_service)
    monkeypatch.setattr(
        ingestion, "distribution_analytics_service", InMemoryDistributionAnalyticsService(f.store)
    )
    monkeypatch.setattr(ingestion.product_intake_service, "get_product", lambda _: {})
    monkeypatch.setattr(
        ingestion.distribution_execution_service, "resolve_experiment", lambda **_: (experiment, "action_id")
    )
    monkeypatch.setattr(
        ingestion.distribution_execution_service,
        "get_action",
        lambda _: SimpleNamespace(platform=SimpleNamespace(value="TELEGRAM")),
    )
    settings = Settings(operator_auth_required=False)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    event = {
        "event_id": str(uuid4()),
        "event_type": "BOT_START",
        "action_id": aid,
        "actor_id": "private-actor",
    }
    with TestClient(app) as client:
        response = client.post(
            f"/v1/products/{f.product}/distribution-events",
            headers={DISTRIBUTION_EVENT_KEY_HEADER: issued.event_key},
            json=event,
        )
        assert response.status_code == 201, response.text
        retry = client.post(
            f"/v1/products/{f.product}/distribution-events",
            headers={DISTRIBUTION_EVENT_KEY_HEADER: issued.event_key},
            json=event,
        )
        assert retry.status_code == 201 and retry.json()["duplicate"]
    now = datetime.now(UTC) + timedelta(seconds=2)
    report = source.read_growth_result_source(
        f.store,
        f.project,
        source.SourceWindow(stamp, now, 1),
        now=now,
    )
    assert report["observed_first_goal_actors"] == report["action_attributed_candidate_actors"] == 1, report[
        "diagnostic_counts"
    ]
    assert report["actual_customers_per_action"] is None
    assert issued.event_key not in repr(report) and "private-actor" not in repr(report)
