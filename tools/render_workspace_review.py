import base64
import json
import os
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
    opportunity_title="ATMOSPHERE · Community conversations | Events, meetups and everyday discussion",
    target_url="https://t.me/example/2148",
    content_text=(
        "I like the idea of getting to know each other over tea. "
        "I would not be shy about starting the conversation either."
    ),
)
history_actions = [action]
channels = [dict(c, mode="OFF", publisher_mode="CLIENT_OWNED") for c in base["channels"]]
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
with TestClient(app) as client:
    response = client.get("/workspace")
    assert response.status_code == 200
    html = response.text


def route(req):
    path = req.request.url.split("partizan.test", 1)[-1].split("?")[0]
    if path.startswith("/workspace/assets/") or path.startswith("/start/assets/"):
        file = ROOT / "app/web" / path.rsplit("/", 1)[-1]
        req.fulfill(
            body=file.read_bytes(), content_type="text/css" if file.suffix == ".css" else "text/javascript"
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
    elif path.endswith("/channels"):
        payload = channels
    elif path.endswith("/telegram-communities"):
        payload = communities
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
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": 1365, "height": 950}, device_scale_factor=1)
    page.route("**/*", route)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("http://partizan.test/workspace?project=project-1")
    page.locator("#design-review").filter(has_text="Review comment").wait_for()
    page.screenshot(path=str(OUT / "01-home-ready.png"), full_page=True)
    page.locator("#design-review").click()
    page.locator("#community-action-title").filter(has_text="Review comment").wait_for()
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
    page.locator("#design-next-title").filter(has_text="Partizan is paused").wait_for()
    page.screenshot(path=str(OUT / "05-home-published.png"), full_page=True)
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
    page.locator('#design-results-nav [data-design-result="progress"]').click()
    page.locator("#current-work").screenshot(path=str(OUT / "09-progress-actions.png"))
    page.locator('#design-results-nav [data-design-result="research"]').click()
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
    assert requests == ["/customer/workspace/project-1/telegram/actions/demo-action/publish"], requests
    assert not errors, errors
    print(
        json.dumps(
            {
                "screenshots": 12,
                "mobile_overflow": False,
                "mock_publishes": 1,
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
