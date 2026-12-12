const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

function workspace(t) {
  const dom = new JSDOM('<html lang="en"><section data-tab-panel="overview"><div id="growth-dashboard"></div></section><section data-tab-panel="channels"></section><section data-tab-panel="settings"></section><button id="overview-fund-button">Fund</button><button id="activation-primary">Search</button></html>', {
    url: 'https://partizan.test/workspace?project=one', runScripts:'outside-only',
  });
  t.after(() => dom.window.close());
  const w = dom.window, d = w.document;
  w.eval(fs.readFileSync(path.resolve(__dirname, '../../app/web/workspace.first-launch.v4.js'), 'utf8'));
  const emit = (name, detail) => w.dispatchEvent(new w.CustomEvent('partizan:' + name, {detail}));
  const load = (data, id = 'one') => emit('workspace-ready', {projectId:id, data});
  const panel = d.getElementById('workspace-first-launch');
  const control = action => panel.querySelector(`[data-launch-action="${action}"]`);
  const emptyHistory = (id = 'one') => {
    emit('community-actions-rendered', {projectId:id, state:'ready', actions:[]});
    emit('discovery-launch-state', {projectId:id, hasNoSearchHistory:true});
  };
  return {w, d, emit, load, emptyHistory, panel, control};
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
  const {d, w, panel, load, emptyHistory, emit, control} = workspace(t);
  const data = fresh();
  data.preview_opportunity = opportunity;
  emptyHistory();
  load(data);
  emit('channel-launch-state', {projectId:'other', connectionStatus:'ACTIVE', username:'wrong'});
  assert.doesNotMatch(panel.textContent, /@wrong/);
  emit('channel-launch-state', {projectId:'one', connectionStatus:'ACTIVE', username:'reader', automationStatus:'DISABLED'});
  control('step-account').click();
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

test('launch setup keeps Telegram permission, funding and channel activation in their own controls', t => {
  const {w, d, panel, load, emptyHistory, emit, control} = workspace(t);
  const data = fresh();
  const telegram = data.channels[0];
  Object.assign(telegram, {publisher_mode:'CLIENT_OWNED', connected:true, execution_ready:true});
  data.preview_opportunity = opportunity;
  Object.assign(data.autopilot.growth_balance, {
    launch_limit_usd:null, available_usd:22, spendable_usd:22,
  });
  const granted = {projectId:'one', connectionStatus:'ACTIVE', username:'real_sender',
    automationStatus:'ENABLED', reviewPolicy:'REQUIRE_APPROVAL', dailyLimit:2, groupJoins:false};
  const calls = [];
  w.fetch = (...args) => { calls.push(args); throw Error('Reviewing launch setup must not call the network'); };
  emptyHistory(); load(data);
  emit('channel-launch-state', {...granted, automationStatus:'DISABLED'});

  control('step-account').click();
  assert.match(panel.textContent, /Sender@real_sender/);
  assert.match(panel.textContent, /Review each message before posting/);
  assert.match(panel.textContent, /Posting limit per 24 hoursNot confirmed/);
  assert.equal(d.activeElement, panel.querySelector('.first-launch-setup'));
  let channel;
  w.addEventListener('partizan:manage-channel', event => {channel = event.detail;});
  control('telegram').click();
  assert.equal(channel.platform, 'TELEGRAM'); assert.equal(channel.focus, 'permissions');
  const returnFromChannels = d.querySelector('[data-tab-panel="channels"] .first-launch-return');
  assert.equal(returnFromChannels.hidden, false);
  emit('channel-launch-state', {...granted, channel:telegram});
  assert.equal(panel.hidden, false, 'Saving a grant does not end setup before promotion is enabled');
  let section;
  w.addEventListener('partizan:workspace-navigate', event => {section = event.detail.section;});
  returnFromChannels.click();
  assert.equal(section, 'overview');
  assert.match(panel.textContent, /Posting limit per 24 hours2/);
  assert.match(panel.textContent, /Joining groupsOff/);
  assert.equal(d.activeElement, panel.querySelector('.first-launch-setup'));

  control('step-funding').click();
  let editor;
  w.addEventListener('partizan:open-spending-limit', event => {editor = event.detail.projectId;});
  control('limit').click();
  assert.equal(editor, 'one');
  let deposits = 0;
  d.getElementById('overview-fund-button').addEventListener('click', () => { deposits++; });
  control('deposit').click();
  assert.equal(section, 'settings');
  assert.equal(deposits, 1);
  const returnFromBudget = d.querySelector('[data-tab-panel="settings"] .first-launch-return');
  assert.equal(returnFromBudget.hidden, false);
  returnFromBudget.click();
  assert.equal(section, 'overview');
  emit('spending-limit-saved', {projectId:'other', balance:{launch_limit_usd:700}});
  assert.doesNotMatch(panel.textContent, /700/);
  emit('spending-limit-saved', {projectId:'one', balance:{launch_limit_usd:18.75, spendable_usd:18.75}});
  assert.match(panel.textContent, /\$18\.75/);
  control('step-terms').click();
  assert.match(panel.textContent, /Review launch terms/);
  assert.match(panel.textContent, /@real_sender/);
  assert.match(panel.textContent, /You confirm each message before it is sent/);
  assert.match(panel.textContent, /Available for new actions\$18\.75/);
  assert.match(panel.textContent, /Research is still in progress/);
  control('promotion').click();
  assert.equal(channel.focus, 'promotion');
  assert.deepEqual(calls, []);

  emit('spending-limit-read', {projectId:'one', balance:{spendable_usd:0}});
  assert.equal(control('promotion'), null);
  assert.match(panel.textContent, /remaining room under the launch limit/);
  emit('channel-launch-state', {...granted, channel:{...telegram, mode:'AUTO'}});
  assert.equal(panel.hidden, true, 'Setup ends when the server reports Telegram promotion enabled');
});
