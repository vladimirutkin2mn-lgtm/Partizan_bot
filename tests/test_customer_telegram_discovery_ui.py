"""Customer Activity screen must expose safe, read-only Telegram discovery detail."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _asset() -> str:
    return (
        ROOT / "app" / "web" / "workspace.live-opportunities.v1.js"
    ).read_text(encoding="utf-8")


def test_activity_includes_discovery_progress_before_live_opportunities() -> None:
    source = _asset()
    assert "How Partizan is finding opportunities" in source
    assert "const ensureDiscoveryPanel =" in source
    assert "const renderDiscovery =" in source
    assert "activity.insertBefore(panel, livePanel)" in source
    assert "/telegram-discovery" in source
    assert "loadDiscovery(projectId)" in source
    assert "No Telegram discovery run recorded" in source


def test_discovery_ui_is_read_only_and_escapes_untrusted_provider_text() -> None:
    source = _asset()
    start = source.index("const renderDiscovery =")
    end = source.index("const freshnessLabel =", start)
    section = source[start:end]
    assert "escapeHtml(stage.label)" in section
    assert "escapeHtml(stage.detail" in section
    assert "escapeHtml(stage.search_query)" in section
    assert "escapeHtml(stage.source)" in section
    assert "escapeHtml(next)" in section
    assert "stage.action_target_url" not in section
    assert "publishability" not in section
    assert "joinTelegram" not in section
    assert "joinCommunity" not in section
    assert "fetch(" not in section
    assert "send(" not in section
    assert "publish(" not in section


def test_project_switch_and_session_loss_do_not_expose_previous_project() -> None:
    source = _asset()
    start = source.index("const loadDiscovery =")
    end = source.index("const load = async () =>", start)
    section = source[start:end]
    assert "credentials: 'same-origin'" in section
    assert "if (currentProjectId() !== projectId) return;" in section
    assert "response.status === 401" in section
    assert "response.status === 403" in section
    assert "panel.classList.add('hidden')" in section
    assert "temporarily unavailable" in section


def test_skipped_draft_has_the_same_meaning_in_activity_and_the_timeline():
    from test_customer_telegram_activity import decision, fixture, view

    from app.telegram_message_precheck import NO_TELEGRAM_CONTEXT

    data = fixture()
    decision(data, outcome="SKIPPED", reasons=[NO_TELEGRAM_CONTEXT])
    execution = view(data).execution
    subprocess.run(
        ["node", "-", execution.model_dump_json()], cwd=ROOT / "app/web", text=True, check=True, input=r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const part = (name, start, end) => {
  const source = fs.readFileSync('workspace.' + name + '.js', 'utf8');
  const i = source.indexOf(start), j = source.indexOf(end, i);
  assert(i >= 0 && j > i);
  return source.slice(i, j);
};
const locale = part('locale.v1', 'const serviceMessages =', "let language =");
const detail = part('live-opportunities.v1', 'const skippedDraft =', 'let publishing = root.');
const timeline = part('acquisition.v3', 'function renderTimeline()',
                      "window.addEventListener('partizan:telegram-search-rendered'");
for (const ru of [false, true]) {
  const execution = JSON.parse(process.argv[2]), stamp = execution.recorded_at;
  const row = {}, panel = {querySelector: key => key === ':scope > ol' ? row : {}};
  let copy;
  const searchEvent = {projectId:'demo', executionAt:stamp, executionState:execution.state,
                       executionReason:execution.reason_code};
  const sandbox = {
    ru, value:{execution}, searchEvent, outcome:{}, statusTime:()=>'', setOptionalText:(_,text)=>{copy=text;},
    project:()=>'demo', current:()=>({}), selected:()=>({end:stamp.slice(0,10)}), $:()=>panel, period:'7',
    localized:(en,other)=>ru ? other : en, actionEvents:null, date:String, esc:String,
    activityCutoffs:()=>({snapshot:Date.parse(stamp), search:Date.parse(stamp), actions:Date.parse(stamp)}),
  };
  vm.runInNewContext(locale + 'const serviceCopy = value => ru ? serviceText(value) : value;'
                     + detail + timeline + 'renderTimeline();', sandbox);
  for (const text of [copy, row.innerHTML]) {
    assert.match(text, ru ? /подходящего текста или фото/ : /no usable text or photo/);
    assert.doesNotMatch(text, /отправк|публикаци|publishing check|confirmed send/i);
  }
}
""",
    )
