"""Render Activity in Node and an isolated browser using the discovery service's stock."""

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from test_telegram_publication_stock import group
from test_telegram_publication_stock import scenario as scenario
from test_telegram_searxng import NOW

from app.telegram_target_selection import TelegramSelectionRow

ASSET = Path(__file__).resolve().parents[1] / "app/web/workspace.live-opportunities.v1.js"


@pytest.fixture
def plans(scenario):
    scenario.action("ready_chat")
    scenario.action("cooling_chat", current=False, sent=NOW - timedelta(hours=12))
    scenario.action("cooling_chat")
    scenario.action("old_chat", current=False)
    reply = scenario.action("reply_chat", kind="REPLY")
    scenario.scan(
        group("ready_chat"), group("cooling_chat"), group("old_chat"),
        TelegramSelectionRow(handle="reply_chat", mode="GROUP_REPLY", access="READY", reason="PENDING"),
    )
    before = scenario.view()
    assert before["groups"] == 2
    scenario.skip(reply)
    return before, scenario.view()


def test_activity_stock_breakdown_is_scoped_localized_and_read_only(plans):
    subprocess.run(
        ["node", "--input-type=module", "-", str(ASSET), json.dumps(plans)],
        input=r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(process.argv[2], 'utf8');
const list = {
  replaceChildren() { this.innerHTML = ''; },
  insertAdjacentHTML(at, html) {
    this.innerHTML = at === 'afterbegin' ? html + this.innerHTML : this.innerHTML + html;
  },
  querySelector(selector) { return selector === '[data-searxng-stock] details' ? this.details : null; },
};
const panel = {
  classList: {remove() {}, add() {}},
  querySelector: selector => selector === '.tg-discovery-list' ? list : {},
};
const document = {
  readyState: 'loading', documentElement: {lang:'en'}, addEventListener() {},
  getElementById: id => id === 'telegram-discovery-panel' ? panel : null,
  querySelector() { return null; },
};
const window = Object.assign(new EventTarget(), {
  location:{search:'?project=pilot'}, clearTimeout() {}, AbortSignal:{},
});
const calls = [];
let payload;
async function fetch(url, options) {
  calls.push([url, options.method || 'GET']);
  return {ok:true, status:200, json:async () => payload};
}
// Drive the real workspace-ready -> loadDiscovery -> renderSources path.
vm.runInNewContext(source, {document, window, fetch, URLSearchParams, CustomEvent});
const plan = {collection:'QUEUED', verification:'RESERVE_EMPTY', reserve_size:0,
  groups:1, channels:1, daily:3, formats:['GROUP']};
async function draw(stock, base = plan) {
  payload = {stages:[], searxng_plan:{...base, stock}};
  const before = calls.length;
  window.dispatchEvent(new CustomEvent('partizan:workspace-ready'));
  await new Promise(setImmediate);
  assert.deepEqual(calls.slice(before), [['/customer/workspace/pilot/telegram-discovery','GET']]);
  return list.innerHTML;
}
const reasons = ['READY','AVAILABLE','COOLDOWN','OLD_PLAN','SKIPPED','HANDLED',
  'PAID','BLOCKED','NO_CONTEXT','UNKNOWN'];
const targets = reasons.map((reason, i) => ({
  reason, handle:'public_' + i, surface:i === 1 ? 'CHANNEL' : 'GROUP', extra:'private_value',
}));
const stock = {ready:1, available:1, excluded:8, partial:false, targets};
const en = await draw(stock);
assert.match(en, /data-searxng-plan.*Addresses in reserve · 0 \/ 50.*data-searxng-stock/s);
assert.match(en, /Ready drafts · 1.*Can prepare · 1.*Excluded · 8/s);
assert.match(en, /@public_0.*Draft ready.*@public_1.*Can prepare.*@public_2.*Waiting period/s);
assert.match(en, /@public_3.*Previous plan.*@public_4.*Skipped.*@public_5.*Already handled/s);
assert.match(en, /@public_6.*Payment required.*@public_7.*Blocked.*@public_8.*No fresh context/s);
assert.match(en, /@public_9.*Not verified/s);
assert.doesNotMatch(en, /private_value|<button|<a |Partial data/);
list.details = {open:true};
document.documentElement.lang = 'ru';
window.dispatchEvent(new CustomEvent('partizan:languagechange'));
assert.equal(calls.length, 1);
assert.match(list.innerHTML, /<details open>.*Разбор по площадкам.*@public_9/s);
const [before, server] = JSON.parse(process.argv[3]);
const initial = await draw(before.stock, before);
assert.match(initial, /Готовые черновики · 2/);
assert.match(initial, /@reply_chat[^@]+Черновик готов/);
const updated = await draw(server.stock, server);
assert.match(updated, /Готовые черновики · 1.*Можно подготовить · 0.*Не учтено · 3/s);
assert.match(updated, /@ready_chat[^@]+Черновик готов/);
assert.match(updated, /@reply_chat[^@]+Пропущено/);
assert.match(updated, /@cooling_chat[^@]+Пауза/);
assert.match(updated, /@old_chat[^@]+Предыдущий план/);
assert.doesNotMatch(updated, /@public_|private_value|Private text|never-display/);
const ru = await draw({...stock, partial:true, excluded:1, targets:targets.slice(0, 3)},
  {collection:'UNAVAILABLE', verification:'UNAVAILABLE'});
assert.match(ru, /Данные неполные/);
assert.match(ru, /Готовые черновики · 1.*Можно подготовить · 1.*Не учтено · 1/s);
assert.match(ru, /@public_0.*Черновик готов.*@public_1.*Можно подготовить.*@public_2.*Пауза/s);
assert.doesNotMatch(ru, /Ready drafts|@public_3/);
const empty = await draw({ready:0, available:0, excluded:0, partial:false, targets:[]},
  {...plan, channels:0, groups:0});
assert.match(empty, /Готовые черновики · 0/);
assert.doesNotMatch(empty, /<details/);
const old = await draw(undefined);
assert.match(old, /Каналы 1 · Группы 1/);
assert.doesNotMatch(old, /data-searxng-stock|Готовые черновики/);
for (const malformed of [null, {...stock, ready:null}, {...stock, excluded:-1}, {...stock, ready:2},
    {...stock, targets:'private_value'}, {...stock, partial:'false'}]) {
  assert.equal(await draw(malformed), old);
}
for (const field of [{handle:'<img src=x>'}, {handle:'joinchat'}, {reason:'<script>'},
    {surface:'private_value'}, {reason:'constructor'}, null]) {
  const bad = field && {...targets[0], ...field};
  const html = await draw({...stock, targets:[bad, ...targets.slice(1)]});
  assert.doesNotMatch(html, /<img|joinchat|<script|private_value|constructor/);
}
const paused = await draw(stock, {collection:'PAUSED', verification:'PAUSED'});
assert.doesNotMatch(paused, /@public_|data-searxng-stock/);
""",
        check=True,
        text=True,
    )


def test_discovery_uses_current_plan_after_confirmed_draft_changes(plans):
    subprocess.run(
        ["node", "--input-type=module", "-", str(ASSET), json.dumps(plans)],
        input=r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const [before, after] = JSON.parse(process.argv[3]);
const list = {
  replaceChildren() { this.innerHTML = ''; },
  insertAdjacentHTML(_, html) { this.innerHTML += html; },
  querySelector() { return null; },
};
const panel = {
  classList: {remove() {}, add() {}},
  querySelector: selector => selector === '.tg-discovery-list' ? list : {},
};
const document = {
  readyState: 'loading', documentElement: {lang:'en'}, addEventListener() {}, querySelector() {},
  getElementById(id) {
    if (id === 'telegram-discovery-panel') return panel;
    if (id === 'workspace') return {classList:{contains() {return false;}}};
    if (['channels-table-body','channel-snapshot'].includes(id)) return new EventTarget();
    if (id.startsWith('community-action-')) return Object.assign(new EventTarget(), {value:'Edited'});
  },
};
const window = Object.assign(new EventTarget(), {
  location:{search:'?project=pilot'}, clearTimeout() {}, setTimeout() {}, AbortSignal:{},
});
const requests = [];
let mode = 'success', release;
async function fetch(url, options) {
  requests.push([options.method || 'GET', url]);
  const ok = value => ({ok:true, status:200, json:async () => value});
  if (url.endsWith('/draft')) {
    if (mode === 'error') return {ok:false,status:409,json:async () => ({})};
    if (mode === 'switch') window.location.search = '?project=second';
    return ok({});
  }
  if (url.endsWith('/community-actions')) return ok([]);
  if (mode === 'slow') return new Promise(resolve => {
    release = () => resolve(ok({stages:[], searxng_plan:before}));
  });
  return ok({stages:[], searxng_plan:after});
}
const context = vm.createContext({
  window, document, fetch, URLSearchParams, Event, CustomEvent, MutationObserver:class {},
});
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
// Set only the modal's initial state. Run the real submit, API and discovery handlers.
const channels = fs.readFileSync(process.argv[2].replace('live-opportunities','channels'), 'utf8');
vm.runInContext(channels.slice(0, channels.indexOf('workspaceObserver.observe(workspace')) + `
  window.submit = skip => {
    communityActionsProjectId = 'pilot';
    selectedCommunityAction = {action_id:'review',platform:'TELEGRAM',review_edit_allowed:true};
    return updateReviewedDraft(skip);
  };
})();`, context);
const tick = () => new Promise(setImmediate);
const root = '/customer/workspace/pilot/';
mode = 'slow';
window.dispatchEvent(new CustomEvent('partizan:workspace-ready', {detail:{projectId:'pilot'}}));
assert.equal(typeof release, 'function');
const patch = ['PATCH', root+'telegram/actions/review/draft'];
for (const skip of [true,false]) {
  requests.length = 0;
  mode = 'success';
  await window.submit(skip);
  await tick();
  assert.deepEqual(requests, [patch,['GET',root+'telegram-discovery'],['GET',root+'community-actions']]);
  assert.match(list.innerHTML, /Ready drafts · 1.*@reply_chat[^@]+Skipped/s);
  release();
  await tick();
  assert.doesNotMatch(list.innerHTML, /Ready drafts · 2/);
}
for (mode of ['error','switch']) {
  requests.length = 0;
  await window.submit(true);
  await tick();
  assert.deepEqual(requests, [patch]);
}
""",
        check=True,
        text=True,
    )


def _page(plan, css):
    # Inline assets and an intercepted transport. No application server, credentials or remote content.
    return """<!doctype html><html lang="en"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline';
script-src 'unsafe-inline'">
<style>""" + css + """</style>
<body class="rd-surface ws-simple workspace-task-layout">
<main id="workspace" data-page="activity"><section data-tab-panel="activity"></section></main>
<script>
const plan = """ + json.dumps(plan).replace("<", r"\u003c") + """;
window.fetch = async url => url.endsWith('/telegram-discovery')
  ? {status:200, ok:true, json:async () => ({searxng_plan:plan, stages:[]})}
  : {status:403, ok:false};
window.addEventListener('partizan:discovery-launch-state', () => {
  document.querySelector('.discovery-source-details').open = true;
  const panel = document.querySelector('[data-searxng-stock]');
  panel.querySelector('details').open = true;
  for (const lang of ['en','ru']) {
    document.documentElement.lang = lang;
    window.dispatchEvent(new CustomEvent('partizan:languagechange'));
    const stock = document.querySelector('[data-searxng-stock]');
    if (!stock.querySelector('details').open || stock.querySelectorAll('li').length !== 4
        || !stock.innerText.includes(lang === 'ru' ? 'Предыдущий план' : 'Previous plan')) return;
    for (const width of [320,390,430,768,1280]) {
      const activity = document.querySelector('[data-tab-panel="activity"]');
      activity.style.width = width + 'px';
      if (!stock.clientWidth || stock.scrollWidth > stock.clientWidth + 1
          || stock.clientWidth > width) return;
    }
  }
  document.documentElement.dataset.stockCheck = 'passed';
}, {once:true});
</script><script>""" + ASSET.read_text(encoding="utf-8") + """</script></body></html>"""


def test_local_stock_layout_in_chrome(tmp_path, plans):
    chrome = shutil.which("google-chrome")
    if not chrome:
        pytest.skip("System Chrome is not installed")
    page = tmp_path / "activity.html"
    styles = ["workspace.v1.css", "design.v1.css", "design.native.v1.css", "workspace.tasks.v1.css",
              "customer.v5.css"]
    css = "\n".join((ASSET.parent / file).read_text(encoding="utf-8") for file in styles)
    page.write_text(_page(plans[1], css), encoding="utf-8")
    result = subprocess.run(
        [chrome, "--headless", "--disable-background-networking", "--disable-sync", "--disable-extensions",
         "--disable-component-update", "--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND",
         f"--user-data-dir={tmp_path / 'profile'}", "--dump-dom", page.as_uri() + "?project=pilot"],
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert 'data-stock-check="passed"' in result.stdout
