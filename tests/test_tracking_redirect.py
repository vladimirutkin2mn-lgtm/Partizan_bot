from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.audience_intelligence_service import audience_intelligence_service
from app.config import get_settings
from app.customer_results_connection import ResultsSelection, configure_results
from app.distribution_analytics_service import (
    DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE,
    distribution_analytics_service,
)
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_service import distribution_execution_service
from app.distribution_growth_manager_service import distribution_growth_manager_service
from app.distribution_play_service import distribution_play_service
from app.icp_service import icp_service
from app.main import app
from app.product_intake import product_intake_service
from app.runtime_store import get_runtime_store
from app.telegram_results_links import telegram_tracking_bot_username
from app.tracking_routes import TRACKING_VISITOR_COOKIE

client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARTIZAN_PUBLIC_BASE_URL", raising=False)
    get_settings.cache_clear()
    product_intake_service.reset()
    icp_service.reset()
    audience_intelligence_service.reset()
    distribution_play_service.reset()
    distribution_control_plane_service.reset()
    distribution_execution_service.reset()
    distribution_analytics_service.reset()
    distribution_growth_manager_service.reset()
    client.cookies.clear()
    yield
    monkeypatch.delenv("PARTIZAN_PUBLIC_BASE_URL", raising=False)
    get_settings.cache_clear()
    client.cookies.clear()


def _product() -> str:
    response = client.post(
        "/v1/products",
        json={
            "brief": (
                "Product: Oracle Tracking\n"
                "Description: AI entertainment product with personalized insights.\n"
                "Problem: Users want fast personalized guidance.\n"
                "Value proposition: Personalized answers available on demand.\n"
                "Market: US\n"
                "Language: English\n"
                "Budget: 500\n"
                "Max CAC: 10\n"
                "Goal: Acquire 100 paid users"
            )
        },
    )
    assert response.status_code == 201
    product_id = response.json()["product"]["id"]
    assert client.post(f"/v1/products/{product_id}/confirm").status_code == 200
    assert client.post(f"/v1/products/{product_id}/icps/generate").status_code == 200
    assert client.post(f"/v1/products/{product_id}/distribution/discover").status_code == 200
    assert client.post(f"/v1/products/{product_id}/distribution-plays/generate").status_code == 200
    return product_id


def _prepare(product_id: str, destination_url: str = "https://product.example/start?existing=1") -> dict:
    plays = client.get(f"/v1/products/{product_id}/distribution-plays")
    play = next(item for item in plays.json()["plays"] if item["tactic_id"] == "instagram_ads")
    prepared = client.post(
        f"/v1/products/{product_id}/distribution-plays/{play['id']}/actions/prepare",
        json={"destination_url": destination_url},
    )
    assert prepared.status_code == 200
    return prepared.json()


def _run(plan: dict) -> dict:
    action_id = plan["action"]["id"]
    assert client.post(f"/v1/distribution-actions/{action_id}/approve").status_code == 200
    running = client.post(
        f"/v1/distribution-actions/{action_id}/mark-executed",
        json={"external_reference": "tracking-test"},
    )
    assert running.status_code == 200
    return running.json()


def _enable_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARTIZAN_PUBLIC_BASE_URL", "https://partizan.example")
    get_settings.cache_clear()


def _connect_bot(product_id: str) -> None:
    configure_results(
        UUID(product_id),
        ResultsSelection(asset_type="bot", event_type="BOT_START", bot_url="https://t.me/ExampleBot"),
        fallback_link=None,
    )


def test_direct_tracking_url_is_unchanged_when_public_base_is_not_configured() -> None:
    product_id = _product()
    plan = _prepare(product_id)

    tracking_url = plan["experiment"]["tracking_url"]
    parts = urlsplit(tracking_url)
    query = parse_qs(parts.query)

    assert parts.scheme == "https"
    assert parts.netloc == "product.example"
    assert parts.path == "/start"
    assert query["existing"] == ["1"]
    assert query["utm_source"] == ["partizan"]
    assert query["ptz_experiment"] == [plan["experiment"]["id"]]
    assert query["ptz_action"] == [plan["action"]["id"]]


def test_configured_public_base_generates_redirect_tracking_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    plan = _prepare(product_id)

    experiment = plan["experiment"]
    assert experiment["tracking_url"] == (
        f"https://partizan.example/r/{experiment['referral_token']}"
    )
    assert plan["action"]["tracking_url"] == experiment["tracking_url"]


def test_direct_links_only_tag_the_connected_bot() -> None:
    product_id = _product()
    _connect_bot(product_id)
    for destination in ("https://t.me/AnotherBot", "https://t.me/ExampleBot/app", "https://t.me/mychannel"):
        unchanged = _prepare(product_id, destination)
        assert "start" not in parse_qs(urlsplit(unchanged["experiment"]["tracking_url"]).query)
    tagged = _prepare(product_id, "https://t.me/ExampleBot?utm_term=demo")
    experiment = tagged["experiment"]
    query = parse_qs(urlsplit(experiment["tracking_url"]).query)
    assert query["start"] == [experiment["referral_token"]]
    assert query["utm_term"] == ["demo"]


def test_membership_tracking_uses_verified_project_chat_and_placement_source(monkeypatch) -> None:
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
    from app.results_telegram_membership import BINDINGS

    product_id = _product()
    project_id = uuid4()
    store = get_runtime_store()
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), {"id": str(project_id), "product_id": product_id})
    selection = ResultsSelection(asset_type="channel", event_type="JOIN")
    configure_results(UUID(product_id), selection, None, project_id=project_id)
    store.put(BINDINGS, str(project_id), {"id": -100234, "type": "channel", "username": "OurChannel"})
    links = f"results_tg_links_{project_id}"
    store.put(links, "telegram", {"source": "telegram", "invite_url": "https://t.me/+FromTelegram"})
    destination = "https://t.me/OurChannel?utm_term=example"
    assert urlsplit(_prepare(product_id, destination)["experiment"]["tracking_url"]).path == "/OurChannel"
    store.put(links, "meta", {"source": "meta", "invite_url": "https://t.me/+FromMeta"})
    # Existing invites are used only while the project measurement bot is configured.
    monkeypatch.setattr("app.results_telegram_membership._username", lambda: None)
    assert urlsplit(_prepare(product_id, destination)["experiment"]["tracking_url"]).path == "/OurChannel"
    monkeypatch.setattr("app.results_telegram_membership._username", lambda: "PartizanResultsBot")
    direct = urlsplit(_prepare(product_id, destination)["experiment"]["tracking_url"])
    assert direct.path == "/+FromMeta" and parse_qs(direct.query)["utm_term"] == ["example"]
    for entry in ("OtherChat", "OurChannel/123", "OurChannel?startapp=custom", "+Private"):
        url = _prepare(product_id, "https://t.me/" + entry)["experiment"]["tracking_url"]
        assert urlsplit(url).path == urlsplit("https://t.me/" + entry).path
    _enable_redirect(monkeypatch)
    plan = _prepare(product_id, destination)
    redirect = urlsplit(plan["experiment"]["tracking_url"]).path
    assert urlsplit(client.get(redirect, follow_redirects=False).headers["location"]).path == "/+FromMeta"
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), {"product_id": str(uuid4())})
    unchanged = client.get(redirect, follow_redirects=False).headers["location"]
    assert urlsplit(unchanged).path == "/OurChannel"


def test_existing_published_redirect_picks_up_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    experiment = _run(_prepare(product_id, "https://t.me/ExampleBot"))["experiment"]
    path = urlsplit(experiment["tracking_url"]).path
    before = client.get(path, follow_redirects=False)
    assert before.status_code == 302
    assert "start" not in parse_qs(urlsplit(before.headers["location"]).query)

    _connect_bot(product_id)
    after = client.get(path, follow_redirects=False)
    assert after.status_code == 302
    query = parse_qs(urlsplit(after.headers["location"]).query)
    assert query["start"] == [experiment["referral_token"]]
    assert query["ptz_action"] == [experiment["action_id"]]


@pytest.mark.parametrize("parameter", ["start", "startapp", "startgroup"])
def test_custom_telegram_payload_keeps_working_and_surfaces_conflict(
    monkeypatch: pytest.MonkeyPatch, parameter: str
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    _connect_bot(product_id)
    url = f"https://t.me/ExampleBot?{parameter}=customers_flow"
    with pytest.raises(ValueError, match="уже есть параметры"):
        telegram_tracking_bot_username(url)
    plan = _prepare(product_id, url)
    assert "уже есть параметры" in plan["action"]["operational_metadata"]["telegram_start_tracking_warning"]
    response = client.get(urlsplit(plan["experiment"]["tracking_url"]).path, follow_redirects=False)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query[parameter] == ["customers_flow"]
    if parameter != "start":
        assert "start" not in query


def test_running_redirect_records_visit_and_preserves_destination_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    running = _run(_prepare(product_id))
    experiment = running["experiment"]

    response = client.get(
        f"/r/{experiment['referral_token']}",
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    parts = urlsplit(location)
    query = parse_qs(parts.query)
    assert parts.netloc == "product.example"
    assert query["existing"] == ["1"]
    assert query["utm_source"] == ["partizan"]
    assert query["ptz_experiment"] == [experiment["id"]]
    assert query["ptz_action"] == [running["action"]["id"]]
    assert TRACKING_VISITOR_COOKIE in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]

    analytics = client.get(
        f"/v1/distribution-experiments/{experiment['id']}/analytics"
    )
    assert analytics.status_code == 200
    assert analytics.json()["event_count"] == 1
    assert analytics.json()["metrics"]["visits"] == 1


def test_repeat_click_reuses_visitor_cookie_but_counts_two_visits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    running = _run(_prepare(product_id))
    experiment = running["experiment"]
    path = f"/r/{experiment['referral_token']}"

    first = client.get(path, follow_redirects=False)
    assert first.status_code == 302
    second = client.get(path, follow_redirects=False)
    assert second.status_code == 302
    assert TRACKING_VISITOR_COOKIE not in second.headers.get("set-cookie", "")

    analytics = client.get(
        f"/v1/distribution-experiments/{experiment['id']}/analytics"
    ).json()
    assert analytics["metrics"]["visits"] == 2

    stored_events = get_runtime_store().list_namespace(DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE)
    visit_actors = {
        event["actor_id"]
        for event in stored_events
        if event["experiment_id"] == experiment["id"] and event["event_type"] == "VISIT"
    }
    assert len(visit_actors) == 1
    assert next(iter(visit_actors)).startswith("visitor:")


def test_draft_redirect_still_redirects_but_does_not_record_visit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    plan = _prepare(product_id)
    experiment = plan["experiment"]

    response = client.get(
        f"/r/{experiment['referral_token']}",
        follow_redirects=False,
    )

    assert response.status_code == 302
    analytics = client.get(
        f"/v1/distribution-experiments/{experiment['id']}/analytics"
    )
    assert analytics.status_code == 200
    assert analytics.json()["event_count"] == 0


def test_unknown_referral_token_returns_404_instead_of_redirecting() -> None:
    response = client.get("/r/not-a-real-token", follow_redirects=False)

    assert response.status_code == 404
    assert "location" not in response.headers


def test_request_query_cannot_override_persisted_redirect_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    running = _run(_prepare(product_id))
    experiment = running["experiment"]

    response = client.get(
        f"/r/{experiment['referral_token']}?url=https://evil.example/phish",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert urlsplit(response.headers["location"]).netloc == "product.example"
    assert "evil.example" not in response.headers["location"]


def test_analytics_failure_never_blocks_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_redirect(monkeypatch)
    product_id = _product()
    running = _run(_prepare(product_id))
    experiment = running["experiment"]

    def fail_ingest(*args, **kwargs):
        raise RuntimeError("analytics unavailable")

    monkeypatch.setattr(distribution_analytics_service, "ingest_event", fail_ingest)
    response = client.get(
        f"/r/{experiment['referral_token']}",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert urlsplit(response.headers["location"]).netloc == "product.example"


def test_public_base_url_rejects_path_query_and_non_http_origins() -> None:
    from app.config import Settings

    for invalid in (
        "ftp://partizan.example",
        "https://partizan.example/base",
        "https://partizan.example?x=1",
        "partizan.example",
    ):
        with pytest.raises(ValueError):
            Settings(_env_file=None, partizan_public_base_url=invalid)


def test_profile_route_redirects_only_to_bound_slot_experiment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot_id = uuid4()
    product_id = uuid4()
    experiment_id = uuid4()
    action_id = uuid4()
    slot = SimpleNamespace(
        id=slot_id,
        product_id=product_id,
        metadata={"active_profile_experiment_id": str(experiment_id)},
    )
    experiment = SimpleNamespace(
        id=experiment_id,
        product_id=product_id,
        action_id=action_id,
        tracking_url="https://partizan.example/r/selected",
    )
    action = SimpleNamespace(campaign_slot_id=slot_id)

    monkeypatch.setattr(
        distribution_control_plane_service,
        "find_slot_by_profile_token",
        lambda token: slot,
    )
    monkeypatch.setattr(
        distribution_execution_service,
        "get_experiment",
        lambda value: experiment,
    )
    monkeypatch.setattr(
        distribution_execution_service,
        "get_action",
        lambda value: action,
    )

    response = client.get("/p/stable-profile-token", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "https://partizan.example/r/selected"


def test_profile_route_rejects_cross_slot_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product_id = uuid4()
    experiment_id = uuid4()
    slot = SimpleNamespace(
        id=uuid4(),
        product_id=product_id,
        metadata={"active_profile_experiment_id": str(experiment_id)},
    )
    experiment = SimpleNamespace(
        id=experiment_id,
        product_id=product_id,
        action_id=uuid4(),
        tracking_url="https://partizan.example/r/selected",
    )
    action = SimpleNamespace(campaign_slot_id=uuid4())

    monkeypatch.setattr(
        distribution_control_plane_service,
        "find_slot_by_profile_token",
        lambda token: slot,
    )
    monkeypatch.setattr(
        distribution_execution_service,
        "get_experiment",
        lambda value: experiment,
    )
    monkeypatch.setattr(
        distribution_execution_service,
        "get_action",
        lambda value: action,
    )

    response = client.get("/p/stable-profile-token", follow_redirects=False)

    assert response.status_code == 409
    assert "location" not in response.headers

def test_profile_route_uses_persisted_fallback_before_experiment_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = SimpleNamespace(
        id=uuid4(),
        product_id=uuid4(),
        metadata={
            "profile_route_token": "stable-profile-token",
            "profile_route_fallback_url": "https://product.example/start",
        },
    )
    monkeypatch.setattr(
        distribution_control_plane_service,
        "find_slot_by_profile_token",
        lambda token: slot,
    )

    response = client.get("/p/stable-profile-token", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "https://product.example/start"


def test_profile_route_rejects_invalid_persisted_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = SimpleNamespace(
        id=uuid4(),
        product_id=uuid4(),
        metadata={
            "profile_route_token": "stable-profile-token",
            "profile_route_fallback_url": "javascript:alert(1)",
        },
    )
    monkeypatch.setattr(
        distribution_control_plane_service,
        "find_slot_by_profile_token",
        lambda token: slot,
    )

    response = client.get("/p/stable-profile-token", follow_redirects=False)

    assert response.status_code == 409
    assert "location" not in response.headers

def test_femdom_vanity_route_uses_same_profile_slot_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = SimpleNamespace(
        id=uuid4(),
        product_id=uuid4(),
        metadata={
            "profile_route_alias": "femdom",
            "profile_route_fallback_url": "https://product.example/start",
        },
    )
    monkeypatch.setattr(
        distribution_control_plane_service,
        "find_slot_by_profile_alias",
        lambda alias: slot,
    )

    response = client.get("/femdom", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "https://product.example/start"


def test_femdom_vanity_route_returns_404_when_alias_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(alias: str):
        raise KeyError(alias)

    monkeypatch.setattr(
        distribution_control_plane_service,
        "find_slot_by_profile_alias",
        missing,
    )

    response = client.get("/femdom", follow_redirects=False)

    assert response.status_code == 404
    assert "location" not in response.headers

