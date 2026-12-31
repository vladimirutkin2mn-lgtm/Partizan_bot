import base64
import json
import mimetypes
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from app.main import app

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(os.environ.get("QA_SCREENSHOT_DIR", "/tmp/workspace-review"))
OUT.mkdir(parents=True, exist_ok=True)
base = json.loads((ROOT / "tests/design/fixtures/workspace-review.json").read_text())
project = base["project"]
# Keep this paused manual-review fixture locked, as in the DOM scenarios.
# A launch-unlocked project also loads cached deep research through an existing POST.
project.update(name="Demo project")
data = base["fixture"]
data["project"] = project
data["growth_results"] = {
    "measurement_state": "NO_DATA", "paid_customers": None, "daily_customers": [],
    "customers_by_platform": {},
}
data["autopilot"].update(
    product_id="demo-product",
    paid_customers=0,
    revenue_usd=0,
    cac_usd=None,
    running_experiments=[
        dict(
            experiment_id="e1",
            platform="TELEGRAM",
            action_type="COMMENT",
            status="RUNNING",
            action_status="PREPARED",
        )
    ],
    recent_decisions=[dict(outcome="SKIPPED", reasons=["DRAFT/APPROVED experiment requires resolution"])],
)
data["autopilot"]["growth_balance"].update(available_usd=10, acquisition_spend_usd=0)
action = dict(
    action_id="demo-action",
    experiment_id="e1",
    platform="TELEGRAM",
    action_type="COMMENT",
    action_status="PREPARED",
    experiment_status="DRAFT",
    publisher_mode="CLIENT_OWNED",
    review_publish_allowed=True,
    review_sender_label="@demo_profile",
    review_sender_account_id=27,
    prepared_at="2026-11-26T18:10:00Z",
    opportunity_title="ATMOSPHERE · Community conversations | Events, meetups and everyday discussion",
    target_url="https://t.me/example/2148",
    content_text=(
        "I like the idea of getting to know each other over tea. "
        "I would not be shy about starting the conversation either."
    ),
)
history_actions = [action]
channels = [dict(c, mode="OFF", publisher_mode="CLIENT_OWNED") for c in base["channels"]]
channels[0].update(connected=True, publisher_modes=[
    dict(mode="CLIENT_OWNED", available=True), dict(mode="MANUAL", available=True),
])
communities = [
    dict(community_id="atmosphere", title="ATMOSPHERE", handle="a_sfera",
         community_url="https://t.me/a_sfera", audience_decision="CONFIRMED",
         last_post_url="https://t.me/a_sfera/2148", last_checked_at="2026-11-27T09:40:00Z",
         snapshot_state="CHECKED"),
    dict(community_id="bizarre", title="Bizarre Club", handle="bizarreclubmsk",
         community_url="https://t.me/bizarreclubmsk", audience_decision="CONFIRMED",
         last_post_url="https://t.me/bizarreclubmsk/8706", last_checked_at="2026-11-24T16:10:00Z",
         snapshot_state="OLDER"),
    dict(community_id="excluded", title="CryptoJobsList", audience_decision="REJECTED",
         community_url="https://t.me/cryptojobslist", decision_detail="Rejected by you"),
]
requests = []
errors = []
telegram_connection = dict(status="ACTIVE", telegram_user_id=27, username="demo_profile")
telegram_permission = {}
telegram_connection_error = False
llm_costs = {}
clock = datetime.now(UTC)
activity = dict(
    state="PAUSED", as_of=clock.isoformat(), channel_mode="OFF",
    connection_state="CONNECTED", publication_permission="ENABLED",
    last_success_at=(clock - timedelta(hours=6)).isoformat(),
    last_attempt_at=(clock - timedelta(hours=6, minutes=2)).isoformat(),
    last_publication_at=(clock - timedelta(hours=8)).isoformat(),
    next_at=None, started_at=None, attempt_state="COMPLETED",
)
latest_search = dict(
    started_at=activity["last_attempt_at"],
    completed_at=activity["last_success_at"],
    access=dict(checked=5, ready=1, join_required=1, excluded=3, blocked=2, check_failed=1, other=0),
    draftable_targets=0,
    target_selection=dict(total=5, partial=False, targets=[
        dict(handle="independent_design_community_lab", mode="STANDALONE_POST",
             access="READY", reason="SENDER_UNAVAILABLE", duplicates=1),
        dict(handle="design_events", mode="GROUP_REPLY", access="JOIN_REQUIRED", reason="JOIN_REQUIRED"),
        dict(handle="design_digest", mode="CHANNEL_COMMENT", access="NO_DISCUSSION", reason="NO_DISCUSSION"),
        dict(handle="studio_club", mode="GROUP_REPLY", access="NO_WRITE_ACCESS", reason="NO_WRITE_ACCESS"),
        dict(handle=None, mode="CHANNEL_COMMENT", access="PRECHECK_FAILED", reason="PRECHECK_FAILED"),
    ]),
    drafts_prepared=None,
)
with TestClient(app) as client:
    response = client.get("/workspace")
    assert response.status_code == 200
    html = response.text


story_path = "/customer/workspace/project-1/telegram/visual-stories"


def story_photo(account, key):
    return {"id": key, "url": f"{story_path}/{account}/images/{key}"}


def story_fixture():
    return {
        "project_id": "project-1",
        "profiles": [
            dict(
                id="primary", role="PRIMARY", display_name="Demo account", username="demo_profile",
                about="Notes from the design studio.\nBehind the scenes and new work.",
                photos=[story_photo("primary", key) for key in ("a", "b")], avatar_id="a",
                checked_at=clock.isoformat(), can_generate=False, can_publish=True, history=[],
                draft=dict(**story_photo("primary", "draft"), photo_id="b", status="DRAFT",
                           fingerprint="f" * 64, created_at=clock.isoformat()),
            ),
            dict(
                id="extra", role="POOL", display_name="Second account", username="demo_reserve",
                about="Studio archive", photos=[story_photo("extra", "c")], avatar_id="c",
                checked_at=clock.isoformat(), can_generate=False, can_publish=False, history=[], draft=None,
            ),
        ],
    }


def mock_story_image(path):
    # Geometric placeholders, using no customer media or external resources.
    key = path.rsplit("/", 1)[1]
    shade = {"a": "#b9cfca", "b": "#edcd99", "c": "#c4c7dc", "draft": "#edcd99"}[key]
    height = 320 if key == "draft" else 180
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="180" height="{height}">'
        f'<rect width="180" height="{height}" fill="{shade}"/>'
        f'<circle cx="90" cy="{height//2 - 22}" r="34" fill="#fff9ee"/>'
        f'<rect x="28" y="{height//2 + 24}" width="124" height="180" rx="56" fill="#fff9ee"/></svg>'
    )


def route(req):
    path = req.request.url.split("partizan.test", 1)[-1].split("?")[0]
    if path.startswith(("/workspace/assets/", "/start/assets/", "/site/assets/")):
        file = ROOT / "app/web" / path.rsplit("/", 1)[-1]
        req.fulfill(
            body=file.read_bytes(),
            content_type=mimetypes.guess_type(file.name)[0] or "application/octet-stream",
        )
        return
    if path == "/workspace":
        req.fulfill(body=html, content_type="text/html")
        return
    if req.request.method not in ("GET", "HEAD"):
        requests.append(path)
    payload = {}
    if path == "/customer/account/me":
        payload = base["account"]
    elif path == "/customer/account/projects":
        payload = [project]
    elif path == "/customer/workspace/project-1":
        payload = data
    elif path == "/customer/workspace/project-1/llm-costs":
        payload = llm_costs
    elif path == "/customer/workspace/project-1/telegram-pool":
        payload = {"accounts": [{
            "id": "11111111-1111-4111-8111-111111111111", "revision": 2,
            "status": "CODE_REQUIRED", "phone_mask": "+*******0123",
            "attempt_id": "22222222-2222-4222-8222-222222222222",
            "expires_at": "2099-01-01T00:00:00Z",
        }]}
    elif path == "/fixture-meta.svg":
        req.fulfill(body=mock_story_image("images/a"), content_type="image/svg+xml")
        return
    elif path.endswith("/meta/ad-preview"):
        assert req.request.method == "GET"
        payload = dict(
            project_id=project["project_id"], version="synthetic-v1", headline="English conversation",
            primary_text="A weekly conversation group for new learners. Join us for a practice session.",
            destination_url="https://example.test", image_url="/fixture-meta.svg",
            cta_type="LEARN_MORE", placement="BOTH",
        )
    elif path.endswith("/channels"):
        payload = channels
    elif path.endswith("/product"):
        payload = {"product": {"name": "Demo product", "description": "Saved product facts"},
                   "history": {"earliest_saved_input": "Earliest saved source text",
                               "versions": [
                                   {"revision_id": "demo-a", "confirmed_at": "2026-10-01",
                                    "facts": {"description": "First saved facts"}},
                                   {"revision_id": "demo-b", "confirmed_at": "2026-11-01",
                                    "facts": {"description": "Updated saved facts"}},
                               ]}}
    elif path.endswith("/telegram/connection"):
        if telegram_connection_error:
            req.fulfill(status=503, json={"detail": "Synthetic connection read failure"})
            return
        payload = telegram_connection
    elif path.endswith("/telegram/automation"):
        payload = telegram_permission
    elif path.endswith("/telegram-communities"):
        payload = communities
    elif path.endswith("/telegram-discovery"):
        payload = dict(activity=activity, latest_search=latest_search, stages=[], status="NOT_RUN")
    elif path.endswith("/community-actions"):
        payload = history_actions
    elif (
        path.endswith("/starting-move/draft")
        or path.endswith("/starting-move/setup")
        or path.endswith("/starting-move/execution-request")
    ):
        payload = None
    elif path.endswith("/managed-delivery"):
        payload = []
    elif path == story_path:
        assert req.request.headers.get("x-partizan-story") == "1"
        payload = story_fixture()
    elif path.startswith(story_path + "/"):
        assert req.request.method == "GET"
        req.fulfill(body=mock_story_image(path), content_type="image/svg+xml")
        return
    elif path.endswith("/telegram/profile-packs"):
        payload = []
    elif path.endswith("/distribution-learning"):
        payload = {"entries": []}
    elif path.endswith("/publish"):
        action.update(
            action_status="EXECUTED",
            execution_at="2026-11-27T01:00:00Z",
            executed_url="https://t.me/example/2148?comment=77",
        )
        data["autopilot"]["running_experiments"][0]["action_status"] = "EXECUTED"
        payload = {"outcome": "EXECUTED", "executed_url": action["executed_url"]}
    req.fulfill(json=payload)


with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, executable_path=os.environ.get("QA_BROWSER_EXECUTABLE"))
    page = browser.new_page(viewport={"width": 1365, "height": 950}, device_scale_factor=1)
    page.route("**/*", route)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("http://partizan.test/workspace?project=project-1")
    page.locator("#growth-customers").wait_for()
    page.evaluate("document.fonts.ready")
    assert page.evaluate("document.fonts.check('700 24px Manrope') && document.fonts.check('14px Inter')")
    page.wait_for_function("document.getElementById('design-review').textContent.includes('Review comment')")
    page.screenshot(path=str(OUT / "01-home-ready.png"), full_page=True)
    page.locator('[data-workspace-section="review"]').click()
    page.locator("#workspace-review-queue button[data-review-community-action]").wait_for()
    ready_draft = page.locator('#workspace-review-queue [data-draft-state="ready"]')
    ready_draft.get_by_text("@demo_profile", exact=True).wait_for()
    page.screenshot(path=str(OUT / "59-review-queue.png"))
    page.locator("#workspace-review-queue button[data-review-community-action]").click()
    page.locator("#community-action-title").filter(has_text="Review comment").wait_for()
    assert page.locator("#community-action-sender strong").inner_text() == action["review_sender_label"]
    page.screenshot(path=str(OUT / "02-comment-review.png"))
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(OUT / "03-comment-mobile.png"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Mobile page overflows"
    dialog = page.locator(".community-action-dialog").bounding_box()
    assert dialog and dialog["x"] >= 0 and dialog["x"] + dialog["width"] <= 390
    page.set_viewport_size({"width": 1365, "height": 950})
    page.locator("#community-action-confirm").check()
    page.locator("#community-action-publish").click()
    page.locator("#community-action-title").filter(has_text="Comment published").wait_for()
    page.screenshot(path=str(OUT / "04-comment-published.png"))
    page.locator("#community-action-done").click()
    page.locator('.ws-nav [data-tab="overview"]').click()
    page.locator("#growth-run-title").filter(has_text="Partizan is paused").wait_for()
    page.screenshot(path=str(OUT / "05-home-published.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    resume = page.locator("#resume-button")
    resume.click()
    status_confirmation = page.get_by_role("dialog", name="Resume this project?")
    status_confirmation.wait_for()
    assert status_confirmation.get_by_role("button", name="Cancel").evaluate(
        "button => document.activeElement === button"
    )
    page.screenshot(path=str(OUT / "70-telegram-resume-confirmation-mobile.png"))
    page.keyboard.press("Escape")
    assert not status_confirmation.is_visible()
    assert resume.evaluate("button => document.activeElement === button")
    assert all(not path.endswith("/autopilot/status") for path in requests)
    page.locator('#workspace-navigation .task-more').click()
    page.locator('#workspace-more-panel [data-workspace-section="activity"]').click()
    assert page.locator('#discovery-activity-status [data-activity-action="RESUME"]').is_visible()
    assert not page.locator('.workspace-global-pause').is_visible()
    page.set_viewport_size({"width": 1365, "height": 950})
    # History uses several distinct saved actions, including legacy missing dates.
    action["execution_at"] = "2026-11-26T18:40:00Z"
    history_actions.extend([
        dict(action, action_id="draft-2", experiment_id="e2", action_status="PREPARED",
             execution_at=None, prepared_at="2026-11-27T07:20:00Z",
             target_url="https://t.me/example/2149", executed_url=None,
             content_text="I would start with a good conversation. The rest can wait."),
        dict(action, action_id="draft-3", experiment_id="e3", action_status="PREPARED",
             opportunity_title="Another community · A very long destination title to verify mobile wrapping",
             execution_at=None, prepared_at="2026-11-27T07:05:00Z",
             target_url="https://t.me/another_example/8706", executed_url=None,
             content_text="A thoughtful conversation is a good place to begin. " * 14),
        dict(action, action_id="legacy", experiment_id="e4", action_status="PREPARED",
             execution_at=None, prepared_at=None, target_url=None,
             opportunity_title="Saved group message", action_type="STANDALONE_POST",
             content_text="A saved message with no recorded preparation date."),
    ])
    data["autopilot"]["waiting_experiments"] = [
        dict(experiment_id="e2", platform="TELEGRAM", action_type="COMMENT",
             status="DRAFT", action_status="PREPARED"),
        dict(experiment_id="e3", platform="TELEGRAM", action_type="COMMENT",
             status="DRAFT", action_status="PREPARED"),
    ]
    page.reload()
    page.locator('.ws-nav [data-tab="activity"]').click()
    page.locator('.ws-nav [data-workspace-section="activity"]').click()
    page.locator('#design-results-nav [data-design-result="history"]').click()
    page.locator(".community-action-card").nth(3).wait_for()
    assert page.locator(".community-action-card").count() == 4
    page.screenshot(path=str(OUT / "06-history-desktop.png"), full_page=True)
    page.locator('.community-action-details[data-action-details="draft-2"] > summary').click()
    page.screenshot(path=str(OUT / "07-history-expanded.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(OUT / "08-history-mobile.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "History overflows mobile"
    page.set_viewport_size({"width": 1365, "height": 950})
    page.locator('.ws-nav [data-workspace-section="activity"]').click()
    page.locator('#design-results-nav [data-design-result="progress"]').click()
    page.locator("#current-work").screenshot(path=str(OUT / "09-progress-actions.png"))
    page.locator('.ws-nav [data-workspace-section="strategy"]').click()
    sources = page.locator("#telegram-communities-panel")
    sources.wait_for()
    assert sources.locator("#tg-saved-list .tg-community-card").count() == 2
    assert "CryptoJobsList" not in sources.locator("#tg-saved-list").inner_text()
    sources.screenshot(path=str(OUT / "10-telegram-saved.png"))
    sources.locator("#tg-excluded-tab").click()
    assert "CryptoJobsList" in sources.locator("#tg-excluded-list").inner_text()
    sources.screenshot(path=str(OUT / "11-telegram-excluded.png"))
    sources.locator("#tg-saved-tab").click()
    page.set_viewport_size({"width": 390, "height": 844})
    sources.screenshot(path=str(OUT / "12-telegram-mobile.png"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Sources overflow mobile"
    # Approved outcome-first Home: measured data, no-data and narrow layouts.
    data["growth_results"] = {
        "measurement_state": "OBSERVED", "paid_customers": 12,
        "daily_customers": [dict(day=f"2026-11-{21+i}", customers=count)
                            for i, count in enumerate([0, 1, 2, 1, 2, 3, 3])],
        "customers_by_platform": {"TELEGRAM": 12},
    }
    data["autopilot"].update(autopilot_status="ACTIVE", blockers=[])
    data["autopilot"]["growth_balance"].update(
        funded_usd=100, used_usd=38.4, available_usd=61.6,
        acquisition_spend_usd=34.9, management_fee_usd=3.5,
    )
    channels[0].update(mode="AUTO", execution_ready=True)
    activity.update(state="SCHEDULED", channel_mode="AUTO", next_at=(clock + timedelta(hours=1)).isoformat())
    page.set_viewport_size({"width": 1365, "height": 1000})
    page.reload()
    page.locator("#growth-customers").filter(has_text="12").wait_for()
    page.locator("#community-action-inbox .community-action-card").nth(3).wait_for(state="attached")
    assert page.locator("#growth-cac").inner_text() == "$3.20"
    assert page.locator("#home-review-tools").get_attribute("open") is None
    page.screenshot(path=str(OUT / "13-growth-home-desktop.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(OUT / "14-growth-home-mobile.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Growth Home overflows mobile"
    page.set_viewport_size({"width": 320, "height": 760})
    page.screenshot(path=str(OUT / "15-growth-home-narrow.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Growth Home overflows 320px"
    data["growth_results"] = {"measurement_state": "NO_DATA", "paid_customers": None,
                              "daily_customers": [], "customers_by_platform": {}}
    data["autopilot"]["autopilot_status"] = "PAUSED"
    activity.update(state="PAUSED", next_at=None)
    page.set_viewport_size({"width": 1365, "height": 1000})
    page.reload()
    page.locator("#growth-run-title").filter(has_text="paused").wait_for()
    assert page.locator("#growth-customers").inner_text() == "—"
    assert page.locator(".growth-bar").count() == 0
    page.screenshot(path=str(OUT / "16-growth-home-no-data.png"), full_page=True)
    page.locator('.ws-nav [data-tab="activity"]').click()
    page.locator('.ws-nav [data-workspace-section="activity"]').click()
    page.locator('#design-results-nav [data-design-result="progress"]').click()
    assert page.locator("#growth-learning-details").get_attribute("open") is None
    page.screenshot(path=str(OUT / "17-growth-progress.png"), full_page=True)
    # The same status projection renders on Home and Progress; no real searches.
    for number, state in enumerate([
        "SCHEDULED", "SEARCHING", "PAUSED", "ACTION_REQUIRED", "DELAYED", "RETRY_SCHEDULED",
    ], start=18):
        data["autopilot"]["autopilot_status"] = "PAUSED" if state == "PAUSED" else "ACTIVE"
        activity.update(
            state=state, as_of=datetime.now(UTC).isoformat(),
            next_at=(clock + timedelta(hours=1)).isoformat()
            if state in {"SCHEDULED", "RETRY_SCHEDULED", "ACTION_REQUIRED"} else None,
            started_at=(clock - timedelta(minutes=2)).isoformat() if state == "SEARCHING" else None,
            attempt_state="FAILED" if state == "RETRY_SCHEDULED" else
            "SEARCHING" if state == "SEARCHING" else "COMPLETED",
            connection_state="NOT_CONNECTED" if state == "ACTION_REQUIRED" else "CONNECTED",
            overdue_at=(clock - timedelta(minutes=15)).isoformat() if state == "DELAYED" else None,
        )
        page.reload()
        status_card = page.locator(f'#growth-dashboard [data-activity-state="{state}"]')
        status_card.wait_for()
        assert status_card.locator(".telegram-activity-details").get_attribute("open") is None
        status_card.screenshot(path=str(OUT / f"{number:02d}-activity-{state.lower()}.png"))
    activity.update(state="ACTION_REQUIRED", connection_state="NOT_CONNECTED")
    page.reload()
    page.locator('#growth-dashboard [data-activity-state="ACTION_REQUIRED"]').wait_for()
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(OUT / "24-activity-mobile.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Activity overflows mobile"
    page.set_viewport_size({"width": 320, "height": 760})
    page.screenshot(path=str(OUT / "25-activity-narrow.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Activity overflows 320px"
    # Approved Results analysis: period changes, dated costs, attribution and no data.
    def performance_period(days, customers, spend):
        start = clock.date() - timedelta(days=days - 1)
        return dict(
            days=days,
            start=start.isoformat(),
            end=clock.date().isoformat(),
            payment_state="OBSERVED",
            spend_state="OBSERVED",
            customers=customers,
            spent_usd=spend,
            cost_per_customer_usd=spend / customers,
            daily=[
                dict(
                    day=(start + timedelta(days=i)).isoformat(),
                    customers=customers if i == days - 1 else 0,
                    spent_usd=spend if i == days - 1 else 0,
                )
                for i in range(days)
            ],
            channels=[
                dict(
                    platform="TELEGRAM",
                    customers=customers,
                    spent_usd=spend - 1,
                    cost_per_customer_usd=(spend - 1) / customers,
                )
            ],
            unassigned_spend_usd=1,
            publication_count=1,
            publication_customers=3,
            publications=[
                dict(
                    action_id="demo-action",
                    platform="TELEGRAM",
                    title=action["opportunity_title"],
                    published_at=(clock - timedelta(days=1)).isoformat(),
                    customers=3,
                    content_text=action["content_text"],
                    target_url=action["target_url"],
                )
            ],
        )

    data["performance"] = dict(
        as_of=clock.isoformat(),
        all_time_spent_usd=38.4,
        periods={"7": performance_period(7, 8, 25.6), "30": performance_period(30, 12, 38.4)},
    )
    page.set_viewport_size({"width": 1365, "height": 1000})
    page.reload()
    page.locator('.ws-nav [data-tab="activity"]').click()
    page.locator("#results-chart-total").filter(has_text="8 customers").wait_for()
    assert page.locator("#results-performance").is_visible()
    assert not page.locator("#telegram-discovery-panel").is_visible()
    page.screenshot(path=str(OUT / "26-results-performance-desktop.png"), full_page=True)
    page.locator("#results-period").select_option("30")
    page.locator("#results-chart-spend").click()
    assert page.locator("#results-chart-total").inner_text() == "$38.40"
    page.screenshot(path=str(OUT / "27-results-performance-month-spend.png"), full_page=True)
    page.locator('[data-performance-detail="0"]').click()
    page.screenshot(path=str(OUT / "28-results-publication-details.png"), full_page=True)
    for width, number in [(390, 29), (320, 30)]:
        page.set_viewport_size({"width": width, "height": 844})
        page.screenshot(path=str(OUT / f"{number}-results-performance-{width}.png"), full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Results overflow mobile"
        assert page.locator('#design-results-nav').evaluate(
            "node => node.scrollWidth <= node.clientWidth"
        ), "Results tabs must fit without clipping"
    for period in data["performance"]["periods"].values():
        period.update(
            payment_state="NO_DATA",
            customers=None,
            cost_per_customer_usd=None,
            publications=[],
            publication_count=0,
            publication_customers=0,
        )
        for row in period["channels"]:
            row.update(customers=None, cost_per_customer_usd=None)
    page.set_viewport_size({"width": 1365, "height": 1000})
    page.reload()
    page.locator('.ws-nav [data-tab="activity"]').click()
    assert page.locator("#results-chart-total").inner_text() == "—"
    page.screenshot(path=str(OUT / "31-results-no-payments.png"), full_page=True)
    for period in data["performance"]["periods"].values():
        period.update(spend_state="UNAVAILABLE", spent_usd=None, unassigned_spend_usd=None)
        for row in period["channels"]:
            row.update(spent_usd=None)
    page.reload()
    page.locator('.ws-nav [data-tab="activity"]').click()
    page.locator("#results-chart-spend").click()
    page.screenshot(path=str(OUT / "32-results-undated-costs.png"), full_page=True)
    # Selected Telegram Manage, synthetic saved state only. No setting is changed.
    telegram_connection.update(status="ACTIVE", display_name="Demo account", username="demo_profile")
    telegram_permission.update(status="ENABLED", max_publishes_per_day=1,
                               allow_community_joins=False, readiness_ok=True)
    channels[0].update(mode="AUTO", publisher_mode="CLIENT_OWNED", connected=True,
                       execution_ready=True, publisher_modes=[dict(mode="CLIENT_OWNED", available=True),
                                                             dict(mode="MANUAL", available=True)])
    data["autopilot"]["autopilot_status"] = "PAUSED"
    page.reload()
    page.locator('.ws-nav [data-tab="channels"]').click()
    page.locator('[data-design-manage="TELEGRAM"]').click()
    page.locator('.channel-manage-account-row').wait_for()
    assert page.locator('.channel-manage-limits').get_attribute('open') is None
    page.screenshot(path=str(OUT / "33-telegram-manage-desktop.png"), full_page=True)
    page.locator('[name="telegram_mode"][value="OFF"]').check()
    assert page.locator('[data-telegram-channel-mode] [type="submit"]').is_enabled()
    page.screenshot(path=str(OUT / "34-telegram-unsaved-mode.png"), full_page=True)
    page.locator('.channel-manage-limits>summary').click()
    page.screenshot(path=str(OUT / "35-telegram-publishing-limits.png"), full_page=True)
    page.locator('.channel-manage-limits>summary').click()
    for width, number in [(390, 36), (320, 37)]:
        page.set_viewport_size({"width": width, "height": 844})
        page.screenshot(path=str(OUT / f"{number}-telegram-manage-{width}.png"), full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Telegram Manage overflow"
        assert page.locator('.channel-manage-modes').evaluate(
            "node => Array.from(node.querySelectorAll('label>span')).every("
            "span => span.getBoundingClientRect().right <= node.getBoundingClientRect().right + 1)"
        ), "Telegram mode descriptions overflow"
    page.set_viewport_size({"width": 1365, "height": 1000})
    telegram_connection.update(status="DISCONNECTED")
    channels[0].update(connected=False, execution_ready=False, execution_blocker="Connect Telegram")
    page.reload()
    page.locator('.ws-nav [data-tab="channels"]').click()
    page.locator('[data-design-manage="TELEGRAM"]').click()
    page.locator('[data-telegram-start]').wait_for()
    page.screenshot(path=str(OUT / "38-telegram-connect.png"), full_page=True)
    telegram_connection_error = True
    page.reload()
    page.locator('.ws-nav [data-tab="channels"]').click()
    page.locator('[data-design-manage="TELEGRAM"]').click()
    page.locator('.channel-manage-account .channel-manage-error').wait_for()
    assert page.locator('[data-telegram-start]').count() == 0
    page.screenshot(path=str(OUT / "39-telegram-connection-unavailable.png"), full_page=True)
    page.set_viewport_size({"width": 1365, "height": 950})
    page.locator('[data-workspace-section="activity"]').click()
    page.screenshot(path=str(OUT / "40-workspace-activity.png"), full_page=True)
    page.locator('[data-workspace-section="strategy"]').click()
    page.screenshot(path=str(OUT / "41-workspace-strategy.png"), full_page=True)
    page.locator('#workspace-project-entry').click()
    page.locator('.project-evidence-nav button').filter(has_text="History").click()
    page.locator('.project-evidence-history details').first.locator('summary').click()
    page.screenshot(path=str(OUT / "42-project-history.png"), full_page=True)
    page.set_viewport_size({"width": 320, "height": 844})
    page.locator('.project-evidence-nav button').filter(has_text="Sources").click()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(OUT / "43-project-sources-320.png"), full_page=True)
    # Native v3 measurement schema, including the historical failed-action shape
    # that previously prevented the undated archive from being constructed.
    data["autopilot"]["autopilot_status"] = "ACTIVE"
    data["autopilot"]["recent_decisions"] = [dict(
        kind="GROWTH_CONTROL", outcome="FAILED", decision="UNKNOWN",
        reasons=["Growth Manager evaluation failed: UUID('synthetic-reference')"],
    )]
    for days in (7, 30):
        period = performance_period(days, 2, 1)
        period.update(payment_state="NO_DATA", customers=None, cost_per_customer_usd=None,
                      unassigned_spend_usd=0)
        period["channels"][0].update(customers=None, spent_usd=1, cost_per_customer_usd=None)
        period["acquisition"] = dict(
            kind="WORK", label="Confirmed publications", count=1, publication_count=1,
            community_count=1, cost_per_result_usd=None, measured_platforms=[],
            channel_counts={"TELEGRAM": 1},
            daily=[dict(day=row["day"], count=int(i == days - 1))
                   for i, row in enumerate(period["daily"])],
            definition="Confirmed work, not acquired customers.",
            coverage_note="Customer response is not measured.",
        )
        data["performance"]["periods"][str(days)] = period
    activity.update(
        state="SCHEDULED",
        as_of=datetime.now(UTC).isoformat(),
        channel_mode="AUTO",
        connection_state="CONNECTED",
        next_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        started_at=None,
        attempt_state="COMPLETED",
        overdue_at=None,
        execution=dict(
            state="BLOCKED",
            reason_code="CONCURRENT_EXECUTION_LIMIT",
            recorded_at=clock.isoformat(),
            message="Automatic publication is waiting: the execution limit is reached.",
        ),
    )
    history_actions[-1].update(action_status="FAILED", execution_at="2026-09-23T12:00:00Z")
    page.set_viewport_size({"width": 1365, "height": 950})
    page.reload()
    page.locator('[data-workspace-section="activity"]').click()
    page.locator('[data-design-result="progress"]').click()
    page.locator('#discovery-activity-status .telegram-activity-outcome').filter(
        has_text='Automatic publication is waiting: the execution limit is reached.',
    ).wait_for()
    assert page.locator('.v3-progress-archive').get_attribute('open') is None
    assert not page.locator('#current-work').is_visible()
    assert 'execution limit' in page.locator('#discovery-activity-status').inner_text()
    page.screenshot(path=str(OUT / "44-v3-execution-status.png"), full_page=True)
    page.locator('#design-results-nav [data-design-result="history"]').click()
    assert page.locator('[data-history-filter="status"]').input_value() == "EXECUTED"
    page.locator('[data-history-filter="status"]').select_option("ALL")
    page.locator('[data-history-filter="days"]').select_option("ALL")
    assert page.locator('.v3-undated-archive').get_attribute('open') is None
    page.locator('.v3-undated-archive > summary').click()
    page.set_viewport_size({"width": 320, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(OUT / "45-v3-history-320.png"), full_page=True)
    page.locator('.task-more').click()
    assert page.locator('.task-more').get_attribute('aria-expanded') == 'true'
    page.locator('[data-workspace-section="strategy"]').click()
    assert 'evaluation failed' not in page.locator('#workspace-strategy-summary').inner_text()
    page.screenshot(path=str(OUT / "46-v3-strategy-320.png"), full_page=True)
    # Follow-up reliability review: precision, saved limits, retained evidence and
    # profile return navigation. Transport remains the same synthetic-only fixture.
    telegram_connection_error = False
    telegram_connection.update(status="ACTIVE")
    channels[0].update(connected=True, execution_ready=True, execution_blocker=None)
    data["autopilot"]["growth_balance"].update(
        funded_usd=10, used_usd=.001, reserved_usd=0, available_usd=9.999,
        acquisition_spend_usd=0, management_fee_usd=0, execution_fee_usd=.001,
    )
    data["performance"].update(all_time_spent_usd=.001, spending_history_reconciled=True,
                               spending_records=[dict(kind="SERVICE_FEE", amount_usd=.001,
                                                      occurred_at=clock.isoformat(),
                                                      description="Telegram execution fee",
                                                      platform="TELEGRAM")])
    for period in data["performance"]["periods"].values():
        period.update(spent_usd=.001, spend_state="OBSERVED")
        period["channels"][0].update(spent_usd=.001)
        period["daily"][-1].update(spent_usd=.001)
        assert sum(row["spent_usd"] for row in period["daily"]) == period["spent_usd"]
        period["publications"][0]["preparation_basis"] = dict(
            prepared_at=clock.isoformat(), product_revision_id="synthetic-revision",
            product_facts=dict(description="Saved product facts"),
            placement_reason="TELEGRAM observed audience evidence: confidence=LOW; fit=0.00",
            approach=dict(hypothesis="Participate in the original conversation"),
        )
    activity.update(
        as_of=clock.isoformat(),
        execution=dict(state="NOT_RECORDED", message="No publishing check recorded after this search."),
        publishing=dict(state="WAITING_LIMIT", max_publishes_per_day=1,
                        next_allowed_at=(clock + timedelta(hours=8)).isoformat(),
                        message="Waiting for the rolling 24-hour publication limit."),
    )
    page.set_viewport_size({"width": 1365, "height": 950})
    page.goto("https://partizan.test/workspace?project=project-1")
    page.locator('#growth-spend').filter(has_text='$0.001').wait_for()
    page.locator('[data-task-search-details]').click()
    page.locator('#discovery-activity-status .telegram-publishing-status').filter(
        has_text='Next publication check allowed after',
    ).wait_for()
    page.screenshot(path=str(OUT / "47-v3-saved-publication-limit.png"), full_page=True)
    page.locator('.ws-nav [data-tab="overview"]').click()
    page.locator('#workspace-balance-entry').click()
    assert '$10.00 added = $0.001 spent + $0.00 reserved + $9.999 available' in page.locator(
        '#workspace-evidence-dialog',
    ).inner_text()
    page.screenshot(path=str(OUT / "48-v3-fractional-balance.png"), full_page=True)
    page.locator('[data-v3-close]').click()
    page.locator('[data-workspace-section="activity"]').click()
    page.locator('[data-design-result="progress"]').click()
    assert 'Total spent · all time$0.001' in page.locator('#customer-economics').text_content()
    page.screenshot(path=str(OUT / "49-v3-canonical-spending.png"), full_page=True)
    page.locator('.ws-nav [data-tab="activity"]').click()
    page.locator('#results-publication-rows [data-v3-publication="demo-action"]').click()
    assert 'not retained at preparation' in page.locator('#workspace-evidence-dialog').inner_text()
    assert 'fit=0.00' not in page.locator('#workspace-evidence-dialog').inner_text()
    page.screenshot(path=str(OUT / "50-v3-readable-placement.png"), full_page=True)
    page.locator('[data-v3-close]').click()
    page.locator('.ws-nav [data-tab="channels"]').click()
    page.locator('[data-design-manage="TELEGRAM"]').click()
    before_stories = list(requests)
    page.locator('[data-v3-profile]').click()
    profiles = page.locator('#workspace-evidence-dialog')
    profiles.filter(has_text='No earlier profile versions saved.').wait_for()
    sender = profiles.locator('[data-story-account="0"]')
    sender.get_by_text("Demo account", exact=False).first.wait_for()
    assert "Notes from the design studio" in sender.inner_text()
    assert sender.locator(".story-portrait").get_attribute("src") == story_path + "/primary/images/b"
    assert sender.locator(".story-draft").get_attribute("src") == story_path + "/primary/images/draft"
    page.wait_for_function('''() => {
        const box = document.querySelector('.story-consent input');
        return box && !box.disabled;
    }''')
    assert not sender.locator('.story-consent input').is_checked()
    assert sender.locator('[data-story-action="publish"]').is_disabled()
    other = profiles.locator('[data-story-account="1"]')
    assert "Studio archive" in other.inner_text()
    assert other.locator(".story-portrait").get_attribute("src") == story_path + "/extra/images/c"
    assert other.locator(".story-compose").count() == 0
    for width in (1365, 390, 320):
        page.set_viewport_size({"width": width, "height": 844})
        assert profiles.evaluate("el => el.scrollWidth <= el.clientWidth && el.offsetWidth <= innerWidth")
        if width == 390:
            sender.locator(".story-draft").scroll_into_view_if_needed()
        if width != 320:
            page.screenshot(path=str(OUT / f"88-story-review-{width}.png"))
    assert requests == before_stories
    page.set_viewport_size({"width": 1365, "height": 950})
    page.locator('[data-v3-close]').click()
    assert page.url.split('#')[-1].startswith('/channels?')
    assert page.locator('.channel-manage-telegram').is_visible()
    page.screenshot(path=str(OUT / "51-v3-profile-return.png"), full_page=True)
    for width, number in [(390, 52), (320, 53)]:
        page.set_viewport_size({"width": width, "height": 844})
        page.locator('.ws-nav [data-tab="overview"]').click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Home overflow"
        page.screenshot(path=str(OUT / f"{number}-v3-publication-limit-{width}.png"), full_page=True)
    # Current customer phase: saved transport grant does not delegate draft approval.
    telegram_permission['review_policy'] = 'REQUIRE_APPROVAL'
    activity['publishing'] = dict(
        state='REVIEW_REQUIRED',
        message='Each Telegram message requires your approval. Review prepared messages in Activity.',
    )
    communities[0].update(
        write_access_state='BLOCKED',
        write_access_detail='The connected account has a recorded write restriction in this community.',
        last_post_url=None,
    )
    page.set_viewport_size({"width": 1365, "height": 950})
    page.goto("https://partizan.test/workspace?project=project-1#/channels?period=7")
    # A hash-only navigation retains the previous open Telegram management panel.
    # Reload the new fixture before entering management from the channel list.
    page.reload()
    page.locator('[data-design-manage="TELEGRAM"]').click()
    page.locator('.channel-manage-limits > summary').click()
    page.locator('.channel-review-policy').filter(has_text='Manual approval required').wait_for()
    assert 'manual approval' in page.locator('.channel-review-policy').inner_text().lower()
    assert 'prepare, approve and publish' not in page.locator('.channel-manage-limits').inner_text()
    page.screenshot(path=str(OUT / "54-telegram-manual-review-policy.png"), full_page=True)
    page.locator('[data-workspace-section="strategy"]').click()
    page.get_by_text('Saved communities & access evidence', exact=True).click()
    blocked = page.locator('[data-community-id="atmosphere"]')
    blocked.locator('.tg-community-write-access').filter(has_text='Writing blocked').wait_for()
    assert 'Audience confirmed' in blocked.inner_text()
    assert 'Writing blocked' in blocked.inner_text()
    assert blocked.locator('a[href="https://t.me/a_sfera/2148"]').count() == 0
    page.screenshot(path=str(OUT / "55-community-audience-access-separate.png"), full_page=True)
    page.set_viewport_size({"width": 320, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Access state overflow"
    page.screenshot(path=str(OUT / "56-community-access-320.png"), full_page=True)

    # This report is available only in the separately enabled internal workspace.
    data['llm_costs_available'] = True
    llm_costs.update(timezone='UTC', periods={})
    for days, period in data['performance']['periods'].items():
        daily = [dict(day=row['day'], request_count=0, priced_request_count=0,
                      estimated_cost_usd=None, by_task=[]) for row in period['daily']]
        daily[-1].update(request_count=4, priced_request_count=2, estimated_cost_usd=.017082, by_task=[
            dict(task='DISCOVERY', request_count=1, priced_request_count=1, estimated_cost_usd=.017),
            dict(task='AUDIENCE', request_count=1, priced_request_count=1, estimated_cost_usd=.000082),
            dict(task='DRAFTING', request_count=2, priced_request_count=0, estimated_cost_usd=None),
        ])
        llm_costs['periods'][days] = dict(
            days=int(days), start=period['start'], end=period['end'], daily=daily,
            request_count=4, priced_request_count=2, estimated_cost_usd=.017082,
        )
    page.set_viewport_size({'width': 1365, 'height': 950})
    page.reload()
    page.locator('.ws-nav [data-tab="activity"]').click()
    costs = page.locator('#results-llm-costs')
    page.locator('[data-task-llm]').click()
    costs.get_by_text('$0.017082 (partial)', exact=True).first.wait_for()
    page.wait_for_function("""() => {
        const summary = document.querySelector('#results-llm-costs summary');
        const box = summary.getBoundingClientRect();
        return box.top >= 0 && box.bottom <= innerHeight;
    }""")
    assert 'No data' in costs.inner_text()
    assert 'Cost unavailable' in costs.inner_text()
    assert 'separate from Growth Balance' in costs.inner_text()
    costs.screenshot(path=str(OUT / "57-v3-llm-costs.png"))
    page.set_viewport_size({'width': 320, 'height': 844})
    page.locator('.v5-report-period [data-report-period="30"]').click()
    assert page.locator('#results-period').input_value() == "30"
    assert costs.locator('.results-llm-daily tbody tr').count() == 30
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'LLM costs overflow'
    costs.screenshot(path=str(OUT / "58-v3-llm-costs-320.png"))

    # iPhone recording regression: delay the channel response on a cold open
    # and again during a refresh of the same project.
    history_actions = []
    activity.update(state="SCHEDULED", next_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    mobile = browser.new_page(viewport={"width": 390, "height": 740}, is_mobile=True, has_touch=True)
    mobile.on("pageerror", lambda error: errors.append(str(error)))
    mobile.route("**/*", route)
    delayed = []
    gate = {"hold_next": True}

    def gate_channel_read(req):
        if gate["hold_next"]:
            gate["hold_next"] = False
            delayed.append(req)
        else:
            route(req)

    mobile.route("**/customer/workspace/project-1/channels", gate_channel_read)
    mobile.goto("https://partizan.test/workspace?project=project-1")
    mobile.locator("#growth-channels [role=status]").wait_for()
    mobile.locator("#growth-run-title").filter(has_text="Next search").wait_for()
    period_control = mobile.locator("#growth-period-control")
    recent = mobile.locator("#workspace-outcome-receipt")
    nav = mobile.locator("#workspace-navigation")
    summary = mobile.locator("#growth-dashboard .growth-summary")
    control_x = period_control.bounding_box()["x"]
    summary_top = summary.bounding_box()["y"]
    recent_top = recent.bounding_box()["y"]
    mobile.screenshot(path=str(OUT / "60-mobile-awaiting-channels.png"))

    telegram = mobile.locator('#growth-channels [data-v3-manage="TELEGRAM"]')
    assert delayed, "Expected an independent channel request"
    delayed.pop().fulfill(json=channels)
    telegram.wait_for()
    # A Telegram card may render from the workspace snapshot before the
    # dedicated channel read finishes. Check the completed list.
    mobile.wait_for_function("""platforms => platforms.every(platform =>
        [...document.querySelectorAll('#growth-channels [data-v3-manage]')]
            .some(card => card.dataset.v3Manage === platform && card.querySelector('.task-channel-icon'))
    )""", arg=[channel["platform"] for channel in channels])
    marks = mobile.locator("#growth-channels .task-channel-icon")
    assert marks.evaluate_all("""icons => {
        const paths = icons.map(icon => getComputedStyle(icon).backgroundImage);
        return new Set(paths).size === icons.length && icons.every(icon =>
            !icon.textContent.trim() &&
            getComputedStyle(icon).backgroundPosition === '50% 50%' &&
            getComputedStyle(icon).backgroundImage.startsWith('url("data:image/svg+xml,')
        );
    }"""), "Overview channel marks must render distinct centered artwork"
    previous_scroll = mobile.evaluate("window.scrollY")
    mobile.locator("#growth-channels").scroll_into_view_if_needed()
    mobile.screenshot(path=str(OUT / "74-mobile-channel-marks.png"))
    mobile.evaluate("y => window.scrollTo(0, y)", previous_scroll)
    mobile.screenshot(path=str(OUT / "60b-mobile-channels-ready.png"))
    assert abs(period_control.bounding_box()["x"] - control_x) <= 1, "Period changed position"
    assert abs(summary.bounding_box()["y"] - summary_top) <= 1, "Summary moved at channel completion"
    assert abs(recent.bounding_box()["y"] - recent_top) <= 1, (
        f"Channel slots moved the next card: {recent_top} -> {recent.bounding_box()['y']}"
    )

    gate["hold_next"] = True
    with mobile.expect_request("**/customer/workspace/project-1/channels"):
        mobile.evaluate("""window.dispatchEvent(new CustomEvent('partizan:community-action-updated',
          {detail:{projectId:'project-1',actionId:'demo-action'}}))""")
    mobile.wait_for_function("document.getElementById('workspace').dataset.channelsBootPending === 'true'")
    assert telegram.is_visible(), "Same-project refresh removed the last confirmed cards"
    assert abs(period_control.bounding_box()["x"] - control_x) <= 1
    assert abs(recent.bounding_box()["y"] - recent_top) <= 1
    assert delayed, "Expected the refreshed channel request"
    delayed.pop().fulfill(json=channels)
    mobile.wait_for_function("!document.getElementById('workspace').dataset.channelsBootPending")

    mobile.locator('[data-workspace-section="review"]').click()
    mobile.get_by_text("No drafts need your review", exact=True).wait_for()
    legal = mobile.locator('.rd-legal-footer [aria-label="Legal links"]')
    footer_gap = nav.bounding_box()["y"] - (legal.bounding_box()["y"] + legal.bounding_box()["height"])
    assert 0 <= footer_gap <= 36, "Legal links should sit just above the tabs on a short screen"
    mobile.screenshot(path=str(OUT / "61-mobile-empty-review.png"))

    mobile.get_by_role("button", name="View latest search").tap()
    activity_status = mobile.locator("#discovery-activity-status")
    search_result = mobile.locator("[data-latest-search-result]")
    search_result.get_by_text("Write access confirmed", exact=True).wait_for()
    schedule = activity_status.locator(".activity-v5-schedule")
    assert schedule.locator("#discovery-run-title").is_visible()
    assert not schedule.locator('[data-activity-action="PAUSE"]').count()
    assert not activity_status.locator('[data-activity-field="next"]').is_visible()
    assert not activity_status.locator('[data-activity-field="last"]').is_visible()
    review_status = activity_status.locator("[data-latest-search-review]")
    review_status.get_by_text("No Telegram drafts need review right now.").wait_for()
    assert review_status.get_by_role("button").count() == 0
    assert not search_result.locator("[data-latest-search-review]").count()
    search_details = search_result.locator(".activity-v5-search-details")
    assert not search_details.locator("[data-latest-search-drafts]").is_visible()
    search_details.locator("summary").click()
    assert search_details.locator("[data-latest-search-drafts]").is_visible()
    assert search_details.locator("[data-target-selection] li").count() == 5
    assert "0 of 5" in search_result.locator("[data-latest-search-targets]").inner_text()
    mobile.set_viewport_size({"width": 320, "height": 740})
    assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")
    search_result.screenshot(path=str(OUT / "84-mobile-telegram-target-selection.png"))
    mobile.set_viewport_size({"width": 390, "height": 740})
    search_details.locator("summary").click()
    assert mobile.locator(".discovery-source-details").get_attribute("open") is None
    review_tab = nav.locator('[data-workspace-section="review"]')
    more_tab = nav.locator(".task-more")
    assert review_tab.get_attribute("aria-current") is None
    assert "Current section: Activity" in more_tab.get_attribute("aria-label")
    for width in (320, 390):
        mobile.set_viewport_size({"width": width, "height": 740})
        assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert review_tab.evaluate("el => getComputedStyle(el).backgroundColor") != more_tab.evaluate(
            "el => getComputedStyle(el).backgroundColor"
        ), "Review queue and Activity both look selected after opening the search result"
    mobile.screenshot(path=str(OUT / "67-mobile-latest-search.png"))

    results_tab = nav.locator('[data-tab="activity"]')
    results_tab.click()
    more = nav.locator(".task-more")
    panel = mobile.locator("#workspace-more-panel")
    for width in (320, 390):
        mobile.set_viewport_size({"width": width, "height": 740})
        bar = nav.bounding_box()
        more.click()
        panel.wait_for()
        assert nav.bounding_box() == bar, "More moved the primary navigation"
        box = panel.bounding_box()
        assert box["y"] + box["height"] < bar["y"], "More items extend into the primary navigation"
        assert results_tab.get_attribute("aria-current") == "page"
        assert panel.get_by_role("button", name="Project settings").is_visible()
        assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")
        mobile.screenshot(path=str(OUT / f"62-mobile-more-{width}.png"))
        more.press("Escape")
        assert not panel.is_visible()

    # Touch can inspect a day directly, including on the denser 30-day plot.
    chart = mobile.locator("#results-chart-bars")
    days = chart.get_by_role("radio")
    results_period = mobile.locator("#results-period")
    day_detail = mobile.locator("#results-day-readout")

    def assert_chart_on_first_screen():
        mobile.evaluate("scrollTo(0, 0)")
        mobile.wait_for_function("scrollY === 0")
        ticks = chart.locator(".results-chart-tick")
        bottom = ticks.evaluate_all("els => Math.max(...els.map(el => el.getBoundingClientRect().bottom))")
        assert ticks.count() and bottom <= nav.bounding_box()["y"], "Chart dates fall below navigation"

    def assert_chart_selection_above_ticks():
        selected = chart.locator('[role="radio"][aria-checked="true"]')
        assert selected.count() == 1
        geometry = selected.evaluate("""button => {
            const plot = button.querySelector('.results-day-plot');
            const axisTop = Math.min(...[...button.parentElement.querySelectorAll('.results-chart-tick')]
                .map(tick => tick.getBoundingClientRect().top));
            const buttonStyle = getComputedStyle(button), plotStyle = getComputedStyle(plot);
            return {buttonBackground: buttonStyle.backgroundColor, buttonShadow: buttonStyle.boxShadow,
                    plotBackground: plotStyle.backgroundColor, plotShadow: plotStyle.boxShadow,
                    focusVisible: button.matches(':focus-visible'), plotOutline: plotStyle.outlineStyle,
                    plotOutlineOffset: parseFloat(plotStyle.outlineOffset),
                    plotBottom: plot.getBoundingClientRect().bottom, axisTop};
        }""")
        assert geometry['buttonBackground'] == 'rgba(0, 0, 0, 0)', geometry
        assert geometry['buttonShadow'] == 'none', geometry
        assert geometry['plotBackground'] != 'rgba(0, 0, 0, 0)', geometry
        assert geometry['plotShadow'] != 'none', geometry
        assert geometry['plotBottom'] <= geometry['axisTop'] + 1, geometry
        if geometry['focusVisible']:
            assert geometry['plotOutline'] != 'none' and geometry['plotOutlineOffset'] <= 0, geometry

    assert results_period.evaluate(
        "p => p.closest('.results-period-group').contains(document.getElementById('results-period-dates'))"
    )
    mobile.get_by_role("heading", name="Publications over time").wait_for()
    assert days.count() == 7
    assert_chart_on_first_screen()
    days.first.tap()
    assert days.first.get_attribute("aria-checked") == "true"
    assert "publication" in day_detail.inner_text()
    days.first.press("ArrowRight")
    assert days.nth(1).get_attribute("aria-checked") == "true"
    assert_chart_selection_above_ticks()
    assert mobile.locator("#results-performance input[type=range]").count() == 0
    mobile.screenshot(path=str(OUT / "65-mobile-results-selected-day.png"))
    mobile.set_viewport_size({"width": 320, "height": 740})
    mobile.locator('.v5-report-period [data-report-period="30"]').tap()
    assert results_period.input_value() == "30"
    assert days.count() == 30
    assert_chart_on_first_screen()
    for day in (days.first, days.last):
        day.tap()
        assert day.get_attribute("aria-checked") == "true"
        assert_chart_selection_above_ticks()
    days.nth(22).tap()
    assert days.nth(22).get_attribute("aria-checked") == "true"
    assert_chart_selection_above_ticks()
    assert mobile.evaluate(
        "document.documentElement.scrollWidth <= innerWidth"
    ), "30-day chart overflows the page"
    mobile.screenshot(path=str(OUT / "66-mobile-results-30-day.png"))
    mobile.locator('.v5-report-period [data-report-period="7"]').tap()
    assert results_period.input_value() == "7"
    mobile.set_viewport_size({"width": 390, "height": 740})

    # Reloading the same workspace in the background must not dismantle Results,
    # hide the LLM entry, or briefly claim a failed read.
    chart.wait_for()
    # Mobile viewport changes and focus scrolling may still be settling when the
    # period select returns. Bring the plot into view before measuring refresh.
    chart.scroll_into_view_if_needed()
    chart.evaluate("""async el => {
        await document.fonts.ready;
        let last = null, stable = 0;
        for (let frame = 0; frame < 60 && stable < 4; frame++) {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const position = el.getBoundingClientRect().top;
            stable = position === last ? stable + 1 : 0;
            last = position;
        }
    }""")
    chart_top = chart.bounding_box()["y"]

    def assert_chart_position():
        assert chart.is_visible()
        top = chart.bounding_box()["y"]
        assert abs(top - chart_top) <= 0.5, (chart_top, top, mobile.evaluate("scrollY"))
    result_total = mobile.locator("#results-chart-total")
    total_text = result_total.inner_text()
    llm_entry = mobile.locator("[data-task-llm]")
    llm_entry.wait_for()
    refreshing_workspace = []
    workspace_url = "**/customer/workspace/project-1"
    mobile.route(workspace_url, lambda req: refreshing_workspace.append(req), times=1)
    with mobile.expect_request(workspace_url):
        mobile.evaluate("""window.dispatchEvent(new CustomEvent('partizan:community-action-updated',
          {detail:{projectId:'project-1'}}))""")
    mobile.wait_for_function("document.getElementById('workspace').dataset.channelsBootPending === 'true'")
    assert_chart_position()
    assert result_total.inner_text() == total_text
    assert not mobile.locator("#results-chart-empty").is_visible()
    assert not mobile.locator("#results-refresh-status").is_visible()
    assert llm_entry.is_visible()
    mobile.screenshot(path=str(OUT / "64-mobile-results-during-refresh.png"))
    assert refreshing_workspace
    refreshing_workspace.pop().fulfill(json=data)
    mobile.wait_for_function("!document.getElementById('workspace').dataset.channelsBootPending")
    assert_chart_position()
    assert result_total.inner_text() == total_text

    nav.locator('[data-tab="overview"]').click()
    mobile.set_viewport_size({"width": 390, "height": 620})
    telegram.scroll_into_view_if_needed()
    assert mobile.evaluate("scrollY") > 0, "Expected a scrolled Overview before entering Telegram"
    telegram.click()
    back = mobile.get_by_role("button", name="← All channels")
    back.wait_for()
    mobile.wait_for_function("scrollY === 0", timeout=3000)
    assert back.bounding_box()["y"] < 240, "Telegram's back link is not near the top"
    assert more.get_attribute("aria-label") == "More · Current section: Channels"
    more.click()
    assert panel.locator('[data-tab="channels"]').get_attribute("aria-current") == "page"
    more.click()
    mobile.screenshot(path=str(OUT / "63-mobile-telegram-entry.png"))
    back.click()
    assert not back.is_visible()
    assert mobile.evaluate("scrollY") == 0
    nav.locator('[data-tab="overview"]').click()
    mobile.locator("#partizan-ui-language").select_option("ru")
    mobile.get_by_role("heading", name="Обзор", exact=True).wait_for()
    trend = mobile.locator("[data-v3-publications-trend]")
    trend.wait_for()
    assert mobile.locator("#growth-measurement-summary strong").inner_text() == "Нет данных"
    assert mobile.locator("#growth-daily .v5-plot").count() == 1
    assert mobile.locator(".workspace-mini-bars").count() == 0
    mobile.screenshot(path=str(OUT / "68-overview-ru.png"))
    trend.tap()
    mobile.get_by_role("heading", name="Результаты", exact=True).wait_for()
    mobile.locator('.v5-report-period [data-report-period="30"]').tap()
    days = mobile.locator("#results-chart-bars [role=radio]")
    assert days.count() == 30
    days.nth(1).tap()
    assert days.nth(1).get_attribute("aria-checked") == "true"
    assert_chart_selection_above_ticks()
    mobile.screenshot(path=str(OUT / "69-results-month-ru.png"))
    mobile.reload()
    mobile.wait_for_function("document.documentElement.lang === 'ru'")
    assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # The overview of an established project can have a quiet week and a non-empty month.
    week = data["performance"]["periods"]["7"]
    week.update(publications=[], publication_count=0, spent_usd=0, publication_customers=0)
    week["acquisition"].update(count=0, publication_count=0, community_count=0, channel_counts={})
    for daily in week["daily"]:
        daily.update(confirmed_publications=0, spent_usd=0)
    for daily in week["acquisition"]["daily"]:
        daily["count"] = 0
    mobile.goto("https://partizan.test/workspace?project=project-1#/overview?period=7")
    mobile.reload()
    month_shortcut = mobile.locator("[data-overview-month]")
    month_shortcut.wait_for()
    mobile.set_viewport_size({"width": 320, "height": 740})
    assert not mobile.locator("[data-v3-publications-trend]").is_visible()
    assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Empty week overflows"

    # Protect the Russian bottom tabs, the hero date against the artwork, and
    # the full customer metric label on small touch screens. A page-wide
    # scrollWidth check alone would miss overlapping text inside adjacent cells.
    for width in (320, 360):
        mobile.set_viewport_size({"width": width, "height": 740})
        labels = nav.evaluate("""nav => {
            const range = document.createRange();
            return [...nav.querySelectorAll(':scope > button')]
                .filter(button => button.getBoundingClientRect().width > 0)
                .map(button => {
                    const box = button.getBoundingClientRect();
                    const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
                    const rects = [];
                    while (walker.nextNode()) {
                        const node = walker.currentNode;
                        if (!node.textContent.trim() || node.parentElement.closest('#task-review-badge')) {
                            continue;
                        }
                        range.selectNodeContents(node);
                        rects.push(...range.getClientRects());
                    }
                    return {text: button.textContent.trim(), height: box.height,
                            buttonLeft: box.left, buttonRight: box.right,
                            left: Math.min(...rects.map(rect => rect.left)),
                            right: Math.max(...rects.map(rect => rect.right)),
                            inside: rects.length > 0 && rects.every(rect =>
                                rect.left >= box.left - 1 && rect.right <= box.right + 1 &&
                                rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1)};
                });
        }""")
        labels.sort(key=lambda label: label['buttonLeft'])
        assert len(labels) == 4, labels
        assert any('Согласование' in label['text'] for label in labels), labels
        assert all(label['inside'] and label['height'] >= 44 for label in labels), (width, labels)
        adjacent = zip(labels[:-1], labels[1:], strict=True)
        assert all(right['left'] - left['right'] >= 4 for left, right in adjacent), (width, labels)
        assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth"), width

        hero_readability = mobile.locator('#growth-period-label').evaluate("""label => {
            const style = getComputedStyle(label);
            const rgb = color => color.match(/[\\d.]+/g).map(Number);
            const luminance = color => rgb(color).slice(0, 3).map(value => {
                const s = value / 255;
                return s <= .04045 ? s / 12.92 : ((s + .055) / 1.055) ** 2.4;
            }).reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0);
            const light = luminance(style.color), dark = luminance(style.backgroundColor);
            const date = label.getBoundingClientRect();
            const controls = document.getElementById('growth-period-control').getBoundingClientRect();
            const card = label.closest('.v5-cover').getBoundingClientRect();
            return {fontSize: parseFloat(style.fontSize), alpha: rgb(style.backgroundColor)[3] ?? 1,
                    contrast: (Math.max(light, dark) + .05) / (Math.min(light, dark) + .05),
                    belowControls: date.top >= controls.bottom - 1,
                    insideCard: date.left >= card.left && date.right <= card.right};
        }""")
        assert hero_readability['fontSize'] >= 12, (width, hero_readability)
        assert hero_readability['alpha'] == 1 and hero_readability['contrast'] >= 4.5, (
            width, hero_readability
        )
        assert hero_readability['belowControls'] and hero_readability['insideCard'], (width, hero_readability)

        customer_label = mobile.locator('#growth-measurement-summary > span')
        assert customer_label.inner_text() == 'Привлечённые клиенты'
        customer_text = customer_label.evaluate("""label => {
            const word = label.firstChild;
            const range = document.createRange();
            const box = label.closest('#growth-measurement-summary').getBoundingClientRect();
            const style = getComputedStyle(label);
            return {hyphens: style.hyphens, wordsFit: [...word.textContent.matchAll(/\\S+/g)].every(match => {
                range.setStart(word, match.index);
                range.setEnd(word, match.index + match[0].length);
                const rects = [...range.getClientRects()];
                return rects.length === 1 && rects[0].left >= box.left - 1 && rects[0].right <= box.right + 1;
            })};
        }""")
        assert customer_text['hyphens'] == 'none' and customer_text['wordsFit'], (width, customer_text)

    mobile.set_viewport_size({"width": 320, "height": 740})
    mobile.screenshot(path=str(OUT / "71-overview-quiet-week-ru-320.png"))
    month_shortcut.tap()
    assert mobile.locator("#growth-period-select").input_value() == "30"
    assert mobile.locator("[data-v3-publications-trend]").is_visible()

    # Cover the wider 430px phone through real navigation in the same already
    # loaded Russian fixture rather than rendering an additional full suite.
    mobile.set_viewport_size({"width": 430, "height": 740})

    def assert_mobile_section(section, visible_selector=None):
        mobile.locator(f'#workspace[data-page="{section}"]').wait_for()
        if visible_selector:
            mobile.locator(visible_selector).wait_for()
        assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
            f"430px {section} overflow"
        )
        assert nav.bounding_box()['height'] >= 44

    def open_more_section(selector):
        more.tap()
        panel.locator(selector).tap()
        assert not panel.is_visible()

    assert_mobile_section('overview', '#growth-dashboard')
    mobile.evaluate("scrollTo(0, 0)")
    mobile.screenshot(path=str(OUT / "81-mobile-overview-ru-430.png"))
    review_tab.tap()
    assert_mobile_section('review', '#workspace-review-queue')
    open_more_section('[data-workspace-section="activity"]')
    assert_mobile_section('activity', '.v5-activity-main')
    mobile.locator('#design-results-nav [data-design-result="history"]').tap()
    assert_mobile_section('activity', '#workspace-history-filters')
    results_tab.tap()
    assert_mobile_section('results', '#results-chart-bars')
    assert_chart_on_first_screen()
    assert_chart_selection_above_ticks()
    chart.scroll_into_view_if_needed()
    mobile.screenshot(path=str(OUT / "82-mobile-results-ru-430.png"))
    open_more_section('[data-tab="channels"]')
    assert_mobile_section('channels', '#channel-snapshot')
    mobile.locator('#channel-snapshot [data-design-manage="TELEGRAM"]').tap()
    assert_mobile_section('channels', '.channel-manage-telegram [data-telegram-manage-back]')
    mobile.locator('.channel-manage-account-row').wait_for()
    status = mobile.locator('.channel-manage-status')
    status.get_by_text("Каждый текст требует согласования", exact=True).wait_for()
    assert "подтверждаете его точный текст" in status.locator('p').inner_text()
    mobile.evaluate("scrollTo(0, 0)")
    mobile.screenshot(path=str(OUT / "83-mobile-telegram-ru-430.png"))
    open_more_section('[data-workspace-section="strategy"]')
    assert_mobile_section('strategy', '#workspace-strategy-summary')
    open_more_section('#workspace-project-entry')
    assert_mobile_section('project', '.project-evidence-nav')
    open_more_section('[data-tab="settings"]')
    assert_mobile_section('settings', '#settings-llm')
    mobile.locator('#settings-llm').tap()
    assert_mobile_section('results', '#results-llm-costs[open]')
    mobile.wait_for_function("""() => {
        const summary = document.querySelector('#results-llm-costs summary').getBoundingClientRect();
        const nav = document.getElementById('workspace-navigation').getBoundingClientRect();
        return summary.top >= 0 && summary.bottom <= nav.top;
    }""")
    mobile.close()

    # Post-672 parity: a route switch from a long page must show the next
    # heading; a short desktop page must not leave legal links mid-screen.
    page.set_viewport_size({"width": 1365, "height": 950})
    page.goto("https://partizan.test/workspace?project=project-1#/results?period=30")
    page.reload()
    page.locator("#results-chart-bars").wait_for()
    page.evaluate("scrollTo(0,document.documentElement.scrollHeight)")
    assert page.evaluate("scrollY") > 0
    page.locator('[data-workspace-section="review"]').click()
    page.get_by_text("No drafts need your review", exact=True).wait_for()
    page.wait_for_function("scrollY === 0")
    desktop_legal = page.locator('.rd-legal-footer [aria-label="Legal links"]')
    box = desktop_legal.bounding_box()
    assert box is not None and 0 <= 950 - box["y"] - box["height"] <= 100, box
    page.screenshot(path=str(OUT / "75-desktop-empty-review.png"))
    page.locator('[data-workspace-section="activity"]').click()
    page.locator(".v5-activity-main").wait_for()
    assert page.locator(".v5-activity-side").is_visible()
    page.screenshot(path=str(OUT / "76-desktop-activity-columns.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    side_y = page.locator(".v5-activity-side").bounding_box()["y"]
    main_y = page.locator(".v5-activity-main").bounding_box()["y"]
    assert side_y < main_y
    page.screenshot(path=str(OUT / "80-mobile-activity-columns.png"), full_page=True)
    page.set_viewport_size({"width": 1365, "height": 950})
    page.locator('[data-tab="settings"]').click()
    page.locator("#settings-llm").click()
    page.wait_for_function("""() => {
        const details = document.getElementById('results-llm-costs');
        const rect = details.querySelector('summary').getBoundingClientRect();
        return details.open && rect.top >= 0 && rect.bottom <= innerHeight;
    }""")
    page.screenshot(path=str(OUT / "77-settings-llm-anchor.png"))

    # A connection response arriving after navigation expands the form above the
    # desktop chart. Scroll anchoring must not push the requested goal off screen.
    goal_page = browser.new_page(viewport={"width": 1365, "height": 740})
    goal_page.route("**/*", route)
    goal_reads = []
    goal_page.route("**/project-1/results-connection", lambda req: goal_reads.append(req))
    goal_page.goto("https://partizan.test/workspace?project=project-1#/results/connect?period=30")
    goal_page.wait_for_function("""() => {
        const card = document.getElementById('results-connection');
        return card.open && scrollY > 0 && card.getBoundingClientRect().top >= 0;
    }""")
    assert len(goal_reads) == 1 and goal_reads[0].request.method == "GET"
    goal_reads[0].fulfill(json={
        "product_id": "demo-product", "asset_type": "website", "event_type": "SIGNUP",
        "status": "awaiting_test", "product_destination": {"kind": "bot", "address": "t.me/demo_bot"},
    })
    goal_page.locator("#rc-product-link").wait_for()
    goal_page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    assert goal_page.locator("#results-connection > summary").bounding_box()["y"] >= 0
    assert goal_page.locator("#rc-asset").bounding_box()["y"] >= 0
    assert goal_page.locator("#results-period").input_value() == "30"
    goal_page.close()

    # Meta is preparation-only in this fixture. Entering or leaving its
    # focused settings must not prepare an ad, mutate placements or launch.
    channels.append(dict(
        channels[0], platform="INSTAGRAM", label="Instagram & Facebook",
        mode="OFF", publisher_mode="PARTIZAN_MANAGED", meta_account_mode="PARTIZAN_MANAGED",
        meta_ad_preview_available=True, meta_ad_preview_enabled=True,
        meta_delivery={"placement": "BOTH"}, connected=False,
    ))
    page.goto("https://partizan.test/workspace?project=project-1#/channels?period=7")
    page.reload()
    meta_card = page.locator('#channel-snapshot [data-design-manage="INSTAGRAM"]')
    meta_card.click()
    meta_settings = page.locator(".channel-manage-meta")
    meta_settings.wait_for()
    assert meta_settings.locator("[data-meta-placement]").input_value() == "BOTH"
    assert meta_settings.locator('[data-meta-ad-preview="view"]').count() >= 1
    assert not page.locator('[data-execution-platform="TELEGRAM"]').is_visible()
    assert meta_settings.locator(".channel-manage-meta-advanced").get_attribute("open") is None
    page.screenshot(path=str(OUT / "78-meta-focused-desktop.png"))
    page.locator("#partizan-ui-language").select_option("ru")
    page.wait_for_function("""() =>
        document.querySelector('.channel-manage-meta [data-meta-placement]')
            ?.closest('label').textContent.includes('Размещение')
    """)
    selected_placement = meta_settings.locator("[data-meta-placement] option:checked")
    assert selected_placement.text_content() == "Facebook и Instagram"
    for width in (320, 390, 430, 768):
        page.set_viewport_size({"width": width, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(OUT / "79-meta-focused-mobile-ru.png"), full_page=True)
    # A focused off-screen field is insufficient. Keep Save and Close visible as well.
    for width in (320, 390):
        page.set_viewport_size({"width": width, "height": 620})
        opener = meta_settings.locator("[data-preview-feedback]").first
        opener.click()
        page.wait_for_function("""() => {
            const modal = document.getElementById('meta-ad-preview');
            const input = modal.querySelector('textarea');
            const close = modal.querySelector('[data-preview-close]').getBoundingClientRect();
            const save = modal.querySelector('form button').getBoundingClientRect();
            const bounds = modal.getBoundingClientRect();
            return document.activeElement === input && close.top >= bounds.top &&
                input.getBoundingClientRect().top >= close.bottom && save.bottom <= bounds.bottom;
        }""")
        page.screenshot(path=str(OUT / f"89-feedback-ru-{width}.png"))
        page.keyboard.press("Escape")
        assert opener.evaluate("button => document.activeElement === button")
    meta_settings.locator("[data-meta-manage-back]").click()
    assert not meta_settings.is_visible()
    assert meta_card.is_visible()

    # An isolated owner can open a pending sign-in without requesting another code.
    assert page.locator("#settings-telegram-pool").get_attribute("hidden") is not None
    data["telegram_pool_available"] = True
    data["account"]["account_id"] = "synthetic-owner"
    page.set_viewport_size({"width": 1365, "height": 950})
    page.goto("https://partizan.test/workspace?project=project-1")
    page.wait_for_function("!document.getElementById('settings-telegram-pool').hidden")
    page.locator("#partizan-ui-language").select_option("ru")
    page.locator('[data-tab="settings"]').click()
    page.locator("#settings-telegram-pool").click()
    pool = page.locator("#telegram-pool")
    pool.get_by_text("Продолжить вход", exact=True).wait_for()
    page.screenshot(path=str(OUT / "84-owner-pool-ru.png"))
    pool.get_by_text("Добавить Telegram", exact=True).click()
    page.locator("#telegram-pool-phone").wait_for()
    page.set_viewport_size({"width": 320, "height": 640})
    assert pool.evaluate("node => node.scrollWidth <= node.clientWidth && node.offsetWidth <= innerWidth")
    pool.get_by_text("К списку", exact=True).click()
    pool.get_by_text("Продолжить вход", exact=True).click()
    page.locator("#telegram-pool-code").wait_for()
    assert pool.evaluate("node => node.scrollWidth <= node.clientWidth && node.offsetWidth <= innerWidth")
    page.screenshot(path=str(OUT / "85-owner-pool-code-320-ru.png"))
    page.keyboard.press("Escape")
    pool.wait_for(state="hidden")
    assert pool.locator("input").count() == 0

    # Use an intercepted, synthetic request. No customer account or live worker.
    search = dict(state="IDLE", can_request=True, joins_allowed=True)
    search_requests = []

    def owner_search(req):
        if req.request.method == "GET":
            req.fulfill(json=dict(activity=activity, latest_search=latest_search, stages=[],
                                  manual_search=search))
            return
        assert req.request.url.endswith("/telegram-discovery/requests")
        assert req.request.method == "POST" and req.request.headers["x-partizan-manual-search"] == "1"
        search_requests.append(req.request.post_data_json["request_id"])
        search.update(state="QUEUED", can_request=False, request_id=search_requests[0])
        req.fulfill(json=search)

    data["autopilot"].update(autopilot_status="ACTIVE", blockers=[])
    channels[0].update(mode="AUTO", connected=True)
    activity.update(state="SCHEDULED", channel_mode="AUTO", connection_state="CONNECTED",
                    next_at=(datetime.now(UTC) + timedelta(hours=2)).isoformat())
    page.route("**/telegram-discovery", owner_search)
    page.route("**/telegram-discovery/requests", owner_search)
    page.set_viewport_size({"width": 1365, "height": 950})
    page.goto("https://partizan.test/workspace?project=project-1#/overview?period=7")
    page.reload()
    page.locator("#partizan-ui-language").select_option("ru")
    page.locator('[data-workspace-section="activity"]').click()
    button = page.locator("[data-request-search]")
    button.filter(has_text="Запустить поиск").wait_for()
    schedule = page.locator("#discovery-activity-status .activity-v5-schedule")
    schedule.screenshot(path=str(OUT / "86-extra-search-ru.png"))
    page.set_viewport_size({"width": 320, "height": 760})
    assert schedule.evaluate("node => node.scrollWidth <= node.clientWidth && node.offsetWidth <= innerWidth")
    assert not search_requests
    button.click()
    button.filter(has_text="Поиск в очереди").wait_for()
    assert button.is_disabled() and len(search_requests) == 1
    schedule.screenshot(path=str(OUT / "87-extra-search-queued-320-ru.png"))

    assert requests == ["/customer/workspace/project-1/telegram/actions/demo-action/publish"], requests
    assert not errors, errors
    print(
        json.dumps(
            {
                "screenshots": len(list(OUT.glob("*.png"))),
                "mobile_overflow": False,
                "mock_publishes": 1,
                "mock_search_requests": len(search_requests),
                "other_mutations": 0,
                "page_errors": errors,
            }
        )
    )
    browser.close()

# Optional text transport for review clients that cannot download Actions ZIPs.
# Only the intercepted synthetic fixture above is rendered by this script.
if os.environ.get("QA_LOG_SCREENSHOTS") == "1":
    for screenshot in sorted(OUT.glob("*.png")):
        encoded = base64.b64encode(screenshot.read_bytes()).decode("ascii")
        print(f"QA_SCREENSHOT {screenshot.name} {encoded}")
