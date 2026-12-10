const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

function workspace(t) {
  const dom = new JSDOM('<html lang="en"><section data-tab-panel="overview"><div id="growth-dashboard"></div></section><button id="activation-primary">Search</button></html>', {
    url: 'https://partizan.test/workspace?project=one', runScripts:'outside-only',
  });
  t.after(() => dom.window.close());
  const w = dom.window, d = w.document;
  w.eval(fs.readFileSync(path.resolve(__dirname, '../../app/web/workspace.first-launch.v4.js'), 'utf8'));
  const emit = (name, detail) => w.dispatchEvent(new w.CustomEvent('partizan:' + name, {detail}));
  const load = (data, id = 'one') => emit('workspace-ready', {projectId:id, data});
  const emptyHistory = (id = 'one') => {
    emit('community-actions-rendered', {projectId:id, state:'ready', actions:[]});
    emit('discovery-launch-state', {projectId:id, hasNoSearchHistory:true});
  };
  return {w, d, emit, load, emptyHistory, panel:d.getElementById('workspace-first-launch')};
}

function fresh() {
  return {
    project:{project_id:'one', brief:'Reader <script>alert()</script>', product_link:'https://reader.example/bot', research_state:'NOT_STARTED'},
    channels_state:'READY', channels:[{platform:'TELEGRAM', mode:'RESEARCH_ONLY', experiment_count:0, connected:false}],
    autopilot:{autopilot_status:'NOT_CONFIGURED', paid_customers:0, growth_balance:{used_usd:0, reserved_usd:0, funded_usd:0},
      running_experiments:[], waiting_experiments:[]},
    performance:{all_time_spent_usd:0, periods:{'30':{publication_count:0, acquisition:{count:0}}}},
  };
}
const opportunity = {title:'Community evidence', url:'https://t.me/reader', rationale:'Discusses fiction', recommended_action:'Check the thread',
  execution_requirement:'Read the group rules', signal_to_watch:'Reader replies', estimated_cost_min_usd:0, estimated_cost_max_usd:0,
  provenance:[{title:'Public discussion', url:'https://t.me/reader/3', snippet:'Reader-supplied quote'}]};

test('a new workspace waits for authoritative history and offers the native research action', t => {
  const {d, panel, load, emptyHistory, emit} = workspace(t);
  const data = fresh();
  data.preview_directions = [{name:'Readers', rationale:'Audience hypothesis'}];
  let research = 0;
  d.getElementById('activation-primary').onclick = () => research++;
  load(data);
  assert.equal(panel.hidden, true);
  emptyHistory();
  assert.equal(panel.hidden, false);
  assert.equal(research, 0);
  assert.equal(panel.querySelector('script'), null);
  assert.equal(panel.querySelector('[data-launch-action="budget"]'), null);
  assert.match(panel.textContent, /Starting hypothesis/);
  panel.querySelector('[data-launch-action="research"]').click();
  assert.equal(research, 1);
  data.autopilot.growth_balance.funded_usd = 20;
  load(data);
  assert.equal(panel.hidden, false);
  assert.match(panel.textContent, /Open market research/);
  emit('discovery-launch-state', {projectId:'one', hasNoSearchHistory:false});
  assert.equal(panel.hidden, true);
});

test('scoped evidence, account and translated controls lead to real channel settings without posting', t => {
  const {d, w, panel, load, emptyHistory, emit} = workspace(t);
  const data = fresh();
  data.preview_opportunity = opportunity;
  emptyHistory();
  load(data);
  emit('channel-launch-state', {projectId:'other', connectionStatus:'ACTIVE', username:'wrong'});
  assert.doesNotMatch(panel.textContent, /@wrong/);
  emit('channel-launch-state', {projectId:'one', connectionStatus:'ACTIVE', username:'reader', automationStatus:'DISABLED'});
  assert.equal(panel.querySelector('blockquote').textContent, opportunity.provenance[0].snippet);
  assert.equal(panel.querySelector('.first-launch-sources a').href, 'https://t.me/reader/3');
  assert.match(panel.textContent, /@reader/);
  panel.querySelector('details').open = true;
  d.documentElement.lang = 'ru';
  emit('languagechange');
  assert.equal(panel.querySelector('details').open, true);
  assert.match(panel.textContent, /Начнём с Telegram/);
  assert.equal(panel.querySelector('blockquote').textContent, opportunity.provenance[0].snippet);
  let managed;
  w.addEventListener('partizan:manage-channel', e => {managed = e.detail.platform;});
  panel.querySelector('[data-launch-action="telegram"]').click();
  assert.equal(managed, 'TELEGRAM');
  emit('community-actions-rendered', {projectId:'one', state:'ready', actions:[{action_status:'PREPARED'}]});
  assert.equal(panel.hidden, true);
});

test('skips invalid sources, preserves a non-Telegram destination and never restarts an older project', t => {
  const {panel, load, emptyHistory, emit, w} = workspace(t);
  const data = fresh();
  data.preview_opportunity = {...opportunity, provenance:[{title:'Bad source', url:'javascript:bad()'}]};
  emptyHistory(); load(data);
  assert.doesNotMatch(panel.textContent, /Bad source|Community evidence/);
  data.preview_opportunity = {...opportunity, url:'https://another.example/thread', estimated_cost_max_usd:15};
  load(data);
  assert.equal(panel.querySelector('[data-launch-action="telegram"]'), null);
  assert.ok(panel.querySelector('[data-launch-action="budget"]'));
  for (const change of [
    d => d.channels[0].experiment_count = 1,
    d => d.autopilot.autopilot_status = 'PAUSED',
    d => d.autopilot.growth_balance.reserved_usd = 2,
    d => d.performance.all_time_spent_usd = null,
    d => d.performance.periods['30'].publication_count = 1,
    d => d.channels_state = 'UNAVAILABLE',
    d => d.autonomous_spend_confirmed = true,
  ]) {
    const changed = fresh(); change(changed); load(changed);
    assert.equal(panel.hidden, true);
  }
  load(data);
  w.history.replaceState({}, '', '?project=two');
  emit('workspace-loading', {projectId:'two', refreshing:false});
  assert.equal(panel.textContent, '');
  emit('workspace-ready', {projectId:'one', data});
  assert.equal(panel.hidden, true);
});

test('unconfirmed and revised products keep old research out of the launch recommendation', t => {
  const {panel, load, emptyHistory, emit} = workspace(t);
  const data = fresh();
  data.preview_opportunity = opportunity;
  data.project.understanding_confirmed = false;
  emptyHistory(); load(data);
  assert.match(panel.textContent, /Review the product brief/);
  assert.doesNotMatch(panel.textContent, /Community evidence/);
  assert.equal(panel.querySelector('[data-launch-action="research"]'), null);
  data.project.understanding_confirmed = true;
  load(data);
  emit('product-evidence-ready', {projectId:'one', data:{product:{status:'CONFIRMED',description:'Revised product'}, dependent_research_status:'REFRESH_REQUIRED'}});
  assert.match(panel.textContent, /Revised product/);
  assert.match(panel.textContent, /Update the research/);
  assert.doesNotMatch(panel.textContent, /Community evidence/);
});

test('the launch summary shows scoped saved limits, opens their editor and hands permission confirmation to the channel', t => {
  const {w, panel, load, emptyHistory, emit} = workspace(t);
  const data = fresh();
  data.channels[0].publisher_mode = 'CLIENT_OWNED';
  data.preview_opportunity = opportunity;
  emptyHistory(); load(data);
  assert.equal(panel.querySelector('[data-launch-action="limit"]'), null);
  data.autopilot.growth_balance.launch_limit_usd = null;
  load(data);
  emit('channel-launch-state', {projectId:'one', connectionStatus:'ACTIVE', username:'real_sender',
    automationStatus:'DISABLED', reviewPolicy:'REQUIRE_APPROVAL', dailyLimit:2, groupJoins:false});
  assert.match(panel.textContent, /Sender@real_sender/);
  assert.match(panel.textContent, /Review each message before posting/);
  assert.match(panel.textContent, /Posting limit per 24 hours2/);
  let editor, channel;
  w.addEventListener('partizan:open-spending-limit', event => {editor = event.detail.projectId;});
  w.addEventListener('partizan:manage-channel', event => {channel = event.detail;});
  panel.querySelector('[data-launch-action="limit"]').click();
  assert.equal(editor, 'one');
  emit('spending-limit-saved', {projectId:'other', balance:{launch_limit_usd:700}});
  assert.doesNotMatch(panel.textContent, /700/);
  emit('spending-limit-saved', {projectId:'one', balance:{launch_limit_usd:18.75}});
  assert.match(panel.textContent, /\$18\.75/);
  panel.querySelector('[data-launch-action="telegram"]').click();
  assert.equal(channel.platform, 'TELEGRAM'); assert.equal(channel.focus, 'permissions');
});
