const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { JSDOM, VirtualConsole } = require('jsdom');

// These are DOM interaction checks with an entirely mocked transport, not visual/browser QA.
const root = path.resolve(__dirname, '../..');
const pages = JSON.parse(execFileSync(process.env.PYTHON || 'python', ['-c', `
import json
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    pages = {path: client.get(path) for path in ('/', '/start', '/workspace')}
    assert all(page.status_code == 200 for page in pages.values())
    print(json.dumps({path: page.text for path, page in pages.items()}))
`], { cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }));
const flush = () => new Promise(resolve => setTimeout(resolve, 35));
const project = { project_id: 'project-1', name: 'A real test project', market: 'United States', goal: 'Get first users', budget_usd: 50, research_state: 'NOT_STARTED', launch_unlocked: false, brief: 'Test product', project_type: 'WEBSITE_PRODUCT', status: 'ACTIVE' };
const account = { email: 'owner@example.test', projects: [project] };
const balance = { available_usd: 53.8, acquisition_spend_usd: 42, funded_usd: 100, used_usd: 46.2, remaining_acquisition_capacity_usd: 48.9, management_fee_usd: 4.2, execution_fee_usd: 0, management_fee_pct: 10, settlement_ready: false };
const fixture = {
  account, project, preview_directions: [],
  autopilot: { growth_balance: balance, paid_customers: 8, cac_usd: 5.25, revenue_usd: 80, autopilot_status: 'PAUSED', product_id: null, meta: { connected: false }, running_experiments: [], waiting_experiments: [], recent_decisions: [], blockers: [] },
};
const channels = ['TELEGRAM', 'REDDIT', 'ANOTHER_SURFACE'].map(platform => ({ platform, label: platform === 'ANOTHER_SURFACE' ? 'Another live channel' : platform, mode: 'RESEARCH_ONLY', publisher_mode: 'MANUAL', publisher_modes: [{ mode: 'MANUAL', available: true }], spend_usd: 0, paid_customers: 0, cac_usd: null, revenue_usd: 0, roas: null, autonomous_execution_available: false, capabilities: [] }));

async function open(route, options = {}) {
  const calls = [], errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', error => errors.push(error));
  const dom = new JSDOM(pages[route], { url: `https://partizan.example${route}${options.query || ''}`, runScripts: 'outside-only', virtualConsole });
  const w = dom.window, d = w.document;
  w.Headers = Headers;
  w.Request = Request;
  w.Response = Response;
  w.CSS = { escape: value => String(value).replace(/[^a-zA-Z0-9_-]/g, char => `\\${char}`) };
  w.scrollTo = () => {};
  w.HTMLElement.prototype.scrollIntoView = function () { this.dataset.testScrolled = 'true'; };
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  w.fetch = async (url, init = {}) => {
    const call = { url: String(url), method: init.method || 'GET', body: init.body && JSON.parse(init.body), credentials: init.credentials, timed: Boolean(init.signal) };
    calls.push(call);
    if (options.hang?.includes(call.url)) {
      return new Promise((_, reject) => {
        init.signal?.addEventListener('abort', () => {
          const error = new Error('aborted');
          error.name = 'AbortError';
          reject(error);
        }, { once: true });
      });
    }
    const override = await options.respond?.(call);
    let payload = override;
    if (payload === undefined) {
      if (call.url === '/customer/account/me' || call.url === '/customer/account/login') payload = account;
      else if (call.url === '/customer/account/projects') payload = [project];
      else if (call.url === '/customer/workspace/project-1') payload = options.fixture || fixture;
      else if (call.url.endsWith('/channels')) payload = channels;
      else if (call.url.endsWith('/starting-move/draft') || call.url.endsWith('/starting-move/setup') || call.url.endsWith('/starting-move/execution-request')) payload = null;
      else if (call.url.endsWith('/community-actions') || call.url.endsWith('/managed-delivery')) payload = [];
      else if (call.url.endsWith('/distribution-learning')) payload = { entries: [] };
      else payload = {};
    }
    const denied = options.signedOut && call.url === '/customer/account/me';
    const failedStatus = options.fail?.[call.url];
    const failed = Number.isInteger(failedStatus);
    const status = denied ? 401 : (failed ? failedStatus : 200);
    const detail = denied ? 'Sign in required' : `Test failure (${status})`;
    const json = async () => denied || failed ? { detail } : structuredClone(payload);
    return {
      ok: !denied && !failed,
      status,
      json,
      clone: () => ({ json }),
    };
  };
  options.beforeScripts?.(w);
  const scripts = [...d.querySelectorAll('script')];
  // Inline scripts execute during parsing, deferred assets execute in document order.
  scripts.filter(s => !s.src).forEach(s => w.eval(s.textContent));
  for (const s of scripts.filter(s => s.src)) {
    const filename = path.basename(new URL(s.src).pathname);
    if (options.deferFirstLaunch && filename === 'workspace.first-launch.v4.js') continue;
    if(options.lateChannelAdapter && filename==='workspace.channels.v1.js') await flush();
    if(options.lateAdapters && filename==='workspace.design.v1.js') await flush();
    w.eval(fs.readFileSync(path.join(root, 'app/web', filename), 'utf8'));
  }
  await flush(); await flush();
  return { w, d, calls, errors, close: () => dom.window.close() };
}
const submit = (ui, id) => {
  const form = ui.d.getElementById(id);
  form.dispatchEvent(new ui.w.SubmitEvent('submit', { bubbles: true, cancelable: true, submitter: form.querySelector('[type=submit]') }));
};
const mutations = ui => ui.calls.filter(call => !['GET', 'HEAD'].includes(call.method));

const manageChannels = () => [{ ...channels[0], label: 'Telegram', mode: 'AUTO', publisher_mode: 'CLIENT_OWNED', connected: true, execution_ready: true, publisher_modes: [{ mode: 'CLIENT_OWNED', available: true }, { mode: 'MANUAL', available: true }] }, channels[1], channels[2]];
const manageConnection = { status: 'ACTIVE', display_name: 'Demo <script>bad()</script>', username: 'demo_profile' };
const managePermission = { status: 'ENABLED', max_publishes_per_day: 1, allow_community_joins: false, readiness_ok: true };
const manageRespond = (rows, extra) => async call => {
  const override = await extra?.(call); if (override !== undefined) return override;
  if (call.url.endsWith('/channels')) return rows;
  if (call.url.endsWith('/telegram/connection')) return manageConnection;
  if (call.url.endsWith('/telegram/automation')) return managePermission;
};
const enterTelegram = async ui => {
  ui.d.querySelector('.ws-nav [data-tab="channels"]').click();
  ui.d.querySelector('[data-design-manage="TELEGRAM"]').click();
  await flush(); await flush();
};
const chooseTelegramMode = (ui, mode) => {
  const radio = ui.d.querySelector(`[name="telegram_mode"][value="${mode}"]`); radio.checked = true;
  radio.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
};

test('Telegram Manage opens only that channel, keeps permission folded and discards unsaved edits on Back', async t => {
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(manageChannels()) }); t.after(ui.close);
  await enterTelegram(ui);
  const pane = ui.d.querySelector('.channel-manage-telegram');
  assert.ok(pane); assert.match(pane.textContent, /Partizan is paused/);
  assert.match(pane.textContent, /@demo_profile/); assert.equal(pane.querySelector('script'), null);
  assert.equal(pane.querySelector('.channel-manage-limits').open, false);
  assert.equal(ui.d.querySelectorAll('#channels-table-body > tr:not([hidden])').length, 1);
  chooseTelegramMode(ui, 'RESEARCH_ONLY');
  assert.equal(ui.d.querySelector('[data-telegram-channel-mode] [type=submit]').disabled, false);
  assert.equal(mutations(ui).length, 0);
  ui.d.querySelector('[data-telegram-manage-back]').click();
  assert.equal(ui.d.querySelector('[data-tab-panel="channels"]').classList.contains('is-managing-telegram'), false);
  await enterTelegram(ui);
  assert.equal(ui.d.querySelector('[name=telegram_mode]:checked').value, 'AUTO');
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('Telegram Save sends one channel-mode update and no authorization, account-mode, discovery or publication write', async t => {
  const rows = manageChannels(); let release;
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(rows, async call => {
    if (call.method === 'PUT' && call.url.endsWith('/channels')) {
      await new Promise(resolve => { release = resolve; }); rows[0].mode = call.body.channels[0].mode; return rows;
    }
  }) }); t.after(ui.close); await enterTelegram(ui);
  chooseTelegramMode(ui, 'RESEARCH_ONLY');
  const form = ui.d.querySelector('[data-telegram-channel-mode]');
  const fire = () => form.dispatchEvent(new ui.w.Event('submit', { bubbles: true, cancelable: true }));
  fire(); fire(); await flush();
  assert.equal(mutations(ui).length, 1); assert.equal(ui.d.querySelector('[name=telegram_mode]').disabled, true);
  assert.deepEqual(mutations(ui)[0].body, { channels: [{ platform: 'TELEGRAM', mode: 'RESEARCH_ONLY' }] });
  release(); await flush(); await flush(); await flush();
  assert.equal(ui.d.querySelector('.channel-manage-badge').textContent, 'Research only');
  assert.equal(ui.d.querySelector('[data-telegram-channel-mode] [type=submit]').disabled, true);
  assert.equal(mutations(ui).length, 1); assert.deepEqual(ui.errors, []);
});

test('Telegram failed settings read provides no editable stale snapshot', async t => {
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(manageChannels()), fail: { '/customer/workspace/project-1/channels': 409 } }); t.after(ui.close);
  // A failed channel GET produces no editable selected-channel snapshot.
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:manage-channel', { detail: { platform: 'TELEGRAM' } }));
  await flush(); await flush();
  assert.equal(ui.d.querySelector('[data-telegram-channel-mode]'), null);
  assert.equal(mutations(ui).length, 0);
});

test('Telegram rejected save keeps the unsaved choice and surfaces the error beside Save', async t => {
  const failures = {};
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(manageChannels()), fail: failures }); t.after(ui.close);
  await enterTelegram(ui); chooseTelegramMode(ui, 'OFF');
  failures['/customer/workspace/project-1/channels'] = 409;
  ui.d.querySelector('[data-telegram-channel-mode]').dispatchEvent(new ui.w.Event('submit', { bubbles: true, cancelable: true }));
  await flush(); await flush();
  assert.match(ui.d.querySelector('.channel-manage-save').textContent, /Test failure \(409\)/);
  assert.equal(ui.d.querySelector('[name=telegram_mode]:checked').value, 'OFF');
  assert.equal(ui.d.querySelector('.channel-manage-badge').textContent, 'Enabled');
  assert.equal(ui.d.querySelector('[data-telegram-channel-mode] [type=submit]').disabled, false);
  assert.equal(mutations(ui).length, 1); assert.deepEqual(ui.errors, []);
});

test('Telegram late save from a previous workspace cannot unlock a new in-flight save', async t => {
  const rows = manageChannels(), releases = [];
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(rows, call => {
    if (call.method === 'PUT' && call.url.endsWith('/channels')) return new Promise(resolve => {
      releases.push(() => resolve(rows));
    });
  }) }); t.after(ui.close); await enterTelegram(ui);
  const fire = () => ui.d.querySelector('[data-telegram-channel-mode]').dispatchEvent(new ui.w.Event('submit', { bubbles: true, cancelable: true }));
  chooseTelegramMode(ui, 'OFF'); fire(); await flush();
  const workspace = ui.d.getElementById('workspace');
  workspace.classList.add('hidden'); await flush();
  workspace.classList.remove('hidden'); await flush(); await flush();
  await enterTelegram(ui); chooseTelegramMode(ui, 'RESEARCH_ONLY'); fire(); await flush();
  assert.equal(releases.length, 2);
  releases[0](); await flush(); await flush();
  assert.equal(ui.d.querySelector('[data-telegram-channel-mode] [type=submit]').disabled, true);
  assert.equal(mutations(ui).length, 2);
  rows[0].mode = 'RESEARCH_ONLY'; releases[1](); await flush(); await flush();
  assert.equal(ui.d.querySelector('[name=telegram_mode]:checked').value, 'RESEARCH_ONLY');
  assert.deepEqual(ui.errors, []);
});

test('Telegram selected channel retains phone, code and 2FA connection flow without authorizing publishing', async t => {
  let stage = 0;
  const rows = manageChannels(); rows[0].connected = false;
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(rows, call => {
    if (call.url.endsWith('/telegram/connection/start')) { stage = 1; return { status: 'CODE_REQUIRED', challenge_id: 'demo-challenge', phone_hint: '***1234' }; }
    if (call.url.endsWith('/telegram/connection/confirm')) {
      if (!call.body.password) { stage = 2; return { status: 'PASSWORD_REQUIRED', challenge_id: 'demo-challenge', phone_hint: '***1234' }; }
      stage = 3; rows[0].connected = true; return manageConnection;
    }
    if (call.url.endsWith('/telegram/connection')) return stage === 3 ? manageConnection : { status: 'DISCONNECTED' };
  }) }); t.after(ui.close); await enterTelegram(ui);
  const fire = selector => ui.d.querySelector(selector).dispatchEvent(new ui.w.Event('submit', { bubbles: true, cancelable: true }));
  ui.d.querySelector('[name=phone_number]').value = '+15550001234'; fire('[data-telegram-start]');
  await flush(); await flush();
  ui.d.querySelector('[name=code]').value = '12345'; fire('[data-telegram-confirm]');
  await flush(); await flush();
  assert.equal(ui.d.querySelector('[data-telegram-confirm] [name=password]').required, true, JSON.stringify({stage, requests: mutations(ui).map(c => c.url), notice: ui.d.getElementById('notice').textContent}));
  ui.d.querySelector('[name=code]').value = '12345'; ui.d.querySelector('[data-telegram-confirm] [name=password]').value = 'synthetic-2fa'; fire('[data-telegram-confirm]');
  await flush(); await flush();
  assert.match(ui.d.querySelector('.channel-manage-account').textContent, /@demo_profile/);
  assert.equal(ui.d.querySelector('[data-telegram-confirm] [name=password]'), null);
  assert.deepEqual(mutations(ui).map(call => call.url.split('/telegram/')[1]), ['connection/start', 'connection/confirm', 'connection/confirm']);
  assert.deepEqual(ui.errors, []);
});

test('Telegram account and permission read failures have no connect/enable form pretending to be a fresh state', async t => {
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(manageChannels()), fail: { '/customer/workspace/project-1/telegram/connection': 503, '/customer/workspace/project-1/telegram/automation': 503 } }); t.after(ui.close);
  await enterTelegram(ui);
  const pane = ui.d.querySelector('.channel-manage-telegram');
  assert.match(pane.textContent, /Account status could not be read/);
  assert.equal(pane.querySelector('[data-telegram-start], [data-telegram-automation-enable]'), null);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('Telegram project change clears connected identity and drafts, and a late read cannot restore them', async t => {
  let delay = false, release;
  const ui = await open('/workspace', { query: '?project=project-1', respond: manageRespond(manageChannels(), call => {
    if (delay && call.url.endsWith('/telegram/connection')) return new Promise(resolve => { release = () => resolve(manageConnection); });
  }) }); t.after(ui.close); await enterTelegram(ui);
  ui.d.querySelector('[data-telegram-manage-back]').click(); delay = true;
  ui.d.querySelector('[data-design-manage="TELEGRAM"]').click(); await flush();
  ui.w.history.replaceState({}, '', '/workspace?project=other');
  ui.d.getElementById('project-switcher').dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  assert.equal(ui.d.querySelector('.channel-manage-telegram'), null);
  release(); await flush(); await flush();
  assert.equal(ui.d.querySelector('.channel-manage-telegram'), null);
  assert.equal(ui.d.getElementById('channels-table-body').textContent.includes('@demo_profile'), false);
  assert.equal(mutations(ui).length, 0);
});

function performanceFixture() {
  const data = structuredClone(fixture);
  const period = (days, customers, spent) => ({
    days, start: days === 7 ? '2026-11-21' : '2026-10-29', end: '2026-11-27',
    payment_state: 'OBSERVED', spend_state: 'OBSERVED', customers, spent_usd: spent,
    cost_per_customer_usd: spent / customers,
    daily: Array.from({ length: days }, (_, i) => ({ day: new Date(Date.UTC(2026, 10, 28 - days + i)).toISOString().slice(0, 10), customers: i === days - 1 ? customers : 0, spent_usd: i === days - 1 ? spent : 0 })),
    channels: [{ platform: 'TELEGRAM', customers, spent_usd: spent - 1, cost_per_customer_usd: (spent - 1) / customers }],
    unassigned_spend_usd: 1, publication_count: 12, publication_customers: 1,
    publications: Array.from({ length: 12 }, (_, i) => ({ action_id: `published-${i}`, title: `Community ${i} <script>bad()</script>`, platform: 'TELEGRAM', published_at: '2026-11-26T12:00:00Z', customers: i === 0 ? 1 : 0, content_text: 'Exact text <script>bad()</script>', target_url: i === 0 ? 'javascript:bad()' : 'https://t.me/example/2148' })),
  });
  data.performance = { as_of: '2026-11-27T20:00:00Z', all_time_spent_usd: 38.4,
    periods: { '7': period(7, 8, 25.6), '30': period(30, 12, 38.4) } };
  return data;
}

test('Results defaults to period analysis, filters all sections and keeps Home status and balance separate', async t => {
  const ui = await open('/workspace', { fixture: performanceFixture() }); t.after(ui.close);
  ui.d.querySelector('.ws-nav [data-tab="activity"]').click(); await flush();
  const root = ui.d.getElementById('results-performance');
  assert.equal(root.hasAttribute('data-design-hidden'), false);
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '8 customers');
  assert.match(ui.d.getElementById('results-channel-rows').textContent, /Unassigned spend/);
  assert.equal(root.querySelector('#growth-balance-details, #discovery-activity-status'), null);
  assert.equal(ui.d.getElementById('results-chart-bars').children.length, 7);
  const period = ui.d.getElementById('results-period'); period.value = '30';
  period.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '12 customers');
  assert.equal(ui.d.getElementById('results-chart-bars').children.length, 30);
  assert.match(ui.d.getElementById('results-channel-rows').textContent, /38\.40/);
  ui.d.getElementById('results-chart-spend').click();
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '$38.40');
  assert.equal(ui.d.getElementById('results-chart-spend').getAttribute('aria-pressed'), 'true');
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('Results details and pagination preserve exact text, reject unsafe URLs and never publish', async t => {
  const ui = await open('/workspace', { fixture: performanceFixture() }); t.after(ui.close);
  const root = ui.d.getElementById('results-performance');
  assert.equal(root.querySelectorAll('[data-performance-detail]').length, 10);
  root.querySelector('[data-performance-detail="0"]').click();
  const detail = ui.d.getElementById('results-publication-0');
  assert.equal(detail.hidden, false);
  assert.match(detail.textContent, /Exact text <script>/);
  assert.equal(root.querySelector('script, a[href^="javascript:"]'), null);
  ui.d.getElementById('results-more-publications').click();
  assert.equal(root.querySelectorAll('[data-performance-detail]').length, 12);
  assert.equal(ui.d.getElementById('results-more-publications').hidden, true);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('Results distinguishes absent measurement from zero and does not revive stale data during a failed refresh', async t => {
  const data = performanceFixture();
  data.performance.periods['7'] = { ...data.performance.periods['7'], payment_state: 'NO_DATA', customers: null, spend_state: 'UNAVAILABLE', spent_usd: null, cost_per_customer_usd: null, daily: [], publications: [], channels: [] };
  const ui = await open('/workspace', { fixture: data }); t.after(ui.close);
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '—');
  assert.equal(ui.d.getElementById('results-chart-empty').hidden, false);
  assert.match(ui.d.getElementById('results-chart-empty').textContent, /No payment data/);
  ui.d.getElementById('results-chart-spend').click();
  assert.match(ui.d.getElementById('results-chart-empty').textContent, /Daily costs are not available/);
  assert.match(ui.d.getElementById('results-spend-note').textContent, /38\.40/);
  ui.d.getElementById('results-period').value = '30';
  ui.d.getElementById('results-period').dispatchEvent(new ui.w.Event('change'));
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '$38.40');
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading', { detail: { projectId: 'project-1' } }));
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '—');
  assert.equal(ui.d.getElementById('results-publication-rows').children.length, 0);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready', { detail: { projectId: 'foreign', data: performanceFixture() } }));
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '—');
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

const llmCostUrl = '/customer/workspace/project-1/llm-costs';
const llmCostReport = () => {
  const row = (day, request_count, priced_request_count, estimated_cost_usd, by_task = []) => ({
    day, request_count, priced_request_count, estimated_cost_usd, by_task,
  });
  const daily = [
    row('2026-11-25', 0, 0, null),
    row('2026-11-26', 1, 1, 0.000134, [{ task: 'AUDIENCE', ...row(null, 1, 1, 0.000134) }]),
    row('2026-11-27', 4, 1, 0.123456, [
      { task: 'DISCOVERY', ...row(null, 1, 1, 0.123456) },
      { task: 'DRAFTING', ...row(null, 3, 0, null) },
    ]),
  ];
  const range = (days, start, rows, request_count, priced_request_count, estimated_cost_usd) => ({
    days, start, end: '2026-11-27', daily: rows, request_count, priced_request_count, estimated_cost_usd,
  });
  return { timezone: 'UTC', periods: {
    '7': range(7, '2026-11-21', daily, 5, 2, 0.12359),
    '30': range(30, '2026-10-29', [row('2026-11-10', 2, 2, 0.2), ...daily], 7, 4, 0.32359),
  } };
};
const openResults = ui => ui.d.querySelector('.ws-nav [data-tab="activity"]').click();
const llmCostsFixture = () => ({ ...performanceFixture(), llm_costs_available: true });

test('LLM costs only load on Results for an enabled session, reflecting the selected period and cost coverage', async t => {
  const ui = await open('/workspace', { fixture: llmCostsFixture(), respond: call => call.url === llmCostUrl ? llmCostReport() : undefined }); t.after(ui.close);
  const card = ui.d.getElementById('results-llm-costs');
  assert.equal(card.hidden, true);
  assert.equal(ui.calls.filter(call => call.url === llmCostUrl).length, 0);
  openResults(ui); await flush();
  assert.equal(card.hidden, false);
  assert.match(card.textContent, /\$0\.12359 \(partial\)/);
  assert.match(card.textContent, /Cost is available for 2 of 5 recorded requests/);
  assert.match(card.textContent, /25 Nov—No data/);
  assert.match(card.textContent, /Draft preparation3Cost unavailable/);
  assert.match(card.textContent, /separate from Growth Balance/);
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '8 customers');
  const picker = ui.d.getElementById('results-llm-day');
  picker.value = '2026-11-26'; picker.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  assert.match(ui.d.getElementById('results-llm-tasks').textContent, /Audience analysis1\$0\.000134/);
  const period = ui.d.getElementById('results-period'); period.value = '30';
  period.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  assert.match(card.textContent, /\$0\.32359 \(partial\)/);
  assert.equal(ui.d.getElementById('results-llm-day').value, '2026-11-26');
  assert.equal(ui.calls.filter(call => call.url === llmCostUrl).length, 1);
  assert.equal(ui.calls.find(call => call.url === llmCostUrl).credentials, 'same-origin');
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('LLM costs are not requested for normal customer sessions and denied internal reads reveal nothing', async t => {
  const regular = await open('/workspace', { fixture: performanceFixture() }); t.after(regular.close);
  openResults(regular); await flush();
  assert.equal(regular.d.getElementById('results-llm-costs').hidden, true);
  assert.equal(regular.calls.filter(call => call.url === llmCostUrl).length, 0);
  const denied = await open('/workspace', { fixture: llmCostsFixture(), fail: { [llmCostUrl]: 403 } }); t.after(denied.close);
  openResults(denied); await flush();
  assert.equal(denied.d.getElementById('results-llm-costs').hidden, true);
  assert.equal(denied.d.getElementById('results-llm-costs-content').textContent, '');
  assert.equal(denied.calls.filter(call => call.url === llmCostUrl).length, 1);
  assert.deepEqual(denied.errors, []);
});

test('LLM costs from a previous project are discarded even if the late response succeeds', async t => {
  let release;
  const ui = await open('/workspace', { fixture: llmCostsFixture(), respond: async call => {
    if (call.url !== llmCostUrl) return;
    await new Promise(resolve => { release = resolve; });
    return llmCostReport();
  } }); t.after(ui.close);
  openResults(ui); await flush();
  assert.match(ui.d.getElementById('results-llm-costs-content').textContent, /Reading daily LLM costs/);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading', { detail: { projectId: 'other' } }));
  release(); await flush();
  assert.equal(ui.d.getElementById('results-llm-costs').hidden, true);
  assert.equal(ui.d.getElementById('results-llm-costs-content').textContent, '');
  assert.deepEqual(ui.errors, []);
});

test('workspace explains reserved campaign budget separately from actual spend', async t => {
  const data = structuredClone(fixture);
  data.autopilot.growth_balance = { ...balance, available_usd: 9.8, reserved_usd: 44 };
  const ui = await open('/workspace', { fixture: data });
  t.after(ui.close);
  assert.match(ui.d.getElementById('balance-available').textContent, /9\.8/);
  assert.match(ui.d.getElementById('balance-available').title, /44.*reserved/);
  assert.match(ui.d.getElementById('overview-balance-benefit').textContent, /44.*reserved/);
  assert.match(ui.d.getElementById('metric-spend').textContent, /42/);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Partizan Meta placement saves independently of account connections and paid actions', async t => {
  const meta = {
    ...channels[0], platform: 'INSTAGRAM', label: 'Instagram & Facebook',
    meta_account_mode: 'PARTIZAN_MANAGED', meta_payment_setup_ready: true,
    connected: true, autonomous_execution_available: true, execution_ready: false,
    execution_blocker: 'Paid advertising is being prepared. Research and planning remain available.',
  };
  const ui = await open('/workspace', { respond(call) {
    if (!call.url.endsWith('/channels')) return;
    if (call.method === 'PUT') {
      meta.meta_delivery = { placement: call.body.channels[0].meta_placement };
    }
    return [...channels, meta];
  } });
  t.after(ui.close);
  const panel = ui.d.querySelector('[data-execution-platform="INSTAGRAM"]');
  assert.ok(panel);
  assert.match(panel.textContent, /You do not need to connect a Meta account/);
  assert.equal(panel.querySelector('[data-connect-channel="INSTAGRAM"]'), null);
  assert.equal(panel.querySelector('.channel-publisher-select'), null);
  const button = ui.d.getElementById('meta-connect');
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, 'Managed by Partizan');
  button.click(); await flush();
  assert.equal(mutations(ui).length, 0);
  const placement = panel.querySelector('[data-meta-placement]');
  assert.deepEqual([...placement.options].map(option => option.value), ['', 'FACEBOOK', 'INSTAGRAM', 'BOTH']);
  assert.match(panel.textContent, /Meta optimizes for link clicks/);
  placement.value = 'INSTAGRAM';
  placement.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  await flush(); await flush();
  assert.deepEqual(mutations(ui).map(call => [call.method, call.url, call.body]), [
    ['PUT', '/customer/workspace/project-1/channels', { channels: [{ platform: 'INSTAGRAM', meta_placement: 'INSTAGRAM' }] }],
  ]);
  assert.equal(ui.d.querySelector('[data-meta-placement]').value, 'INSTAGRAM');
  assert.deepEqual(ui.errors, []);
});

test('turning on Meta prepares a draft without provider setup; opening the card reads that draft', async t => {
  const meta = {...channels[0], platform: 'INSTAGRAM', label: 'Instagram & Facebook',
    meta_ad_preview_available: false, meta_ad_preview_enabled: false};
  const freshProject = {...fixture, project: {...project, understanding_confirmed: true},
    autopilot: {...fixture.autopilot, paid_customers: 0, growth_balance: {...balance, acquisition_spend_usd: 0}}};
  const ui = await open('/workspace', {fixture:freshProject, respond(call) {
    if (call.url.endsWith('/channels')) {
      if (call.method === 'PUT') {
        assert.deepEqual(call.body, {channels:[{platform:'INSTAGRAM',mode:'RESEARCH_ONLY'}]});
        meta.meta_ad_preview_available = meta.meta_ad_preview_enabled = true;
      }
      return [...channels, meta];
    }
    if (call.url.endsWith('/meta/ad-preview')) return {
      project_id:'project-1', version:'v1', primary_text:'Meet our bot', headline:'Demo',
      destination_url:'https://t.me/example_bot', image_url:'/v1/public/creative-blobs/test', cta_type:'LEARN_MORE',
    };
  }});
  t.after(ui.close);
  assert.ok(ui.d.querySelector('.customer-journey-list:not([hidden])'));
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:community-action-updated', {detail:{projectId:'project-1'}}));
  await flush(); await flush();
  assert.doesNotMatch(ui.d.getElementById('notice').textContent, /Cannot set properties/);
  const row = () => ui.d.querySelector('#channel-snapshot .channel-snapshot-row[data-platform="INSTAGRAM"]');
  assert.equal(row().querySelector('[data-meta-ad-preview]'), null);
  const toggle = row().querySelector('input.channel-toggle');
  assert.equal(toggle.checked, false);
  toggle.click(); await flush(); await flush();
  assert.equal(row().querySelector('.channel-toggle').checked, true);
  row().querySelector('[data-meta-ad-preview]').click(); await flush();
  const dialog = ui.d.getElementById('meta-ad-preview');
  assert.equal(dialog.open, true);
  assert.equal(dialog.querySelector('a').href, 'https://t.me/example_bot');
  assert.deepEqual(mutations(ui).map(c => c.url), ['/customer/workspace/project-1/channels']);
  assert.deepEqual(ui.errors, []);
});

test('customer-owned Meta still offers the existing connection flow', async t => {
  const meta = {
    ...channels[0], platform: 'INSTAGRAM', label: 'Instagram & Facebook',
    publisher_mode: 'CLIENT_OWNED', connected: false, autonomous_execution_available: true,
    publisher_modes: [{ mode: 'CLIENT_OWNED', available: true }], execution_ready: false,
    execution_blocker: 'connect Meta first',
  };
  const ui = await open('/workspace', { respond(call) {
    if (call.url.endsWith('/channels')) return [...channels, meta];
  } });
  t.after(ui.close);
  assert.ok(ui.d.querySelector('[data-execution-platform="INSTAGRAM"] [data-connect-channel="INSTAGRAM"]'));
  assert.equal(ui.d.getElementById('meta-connect').disabled, false);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

const productCard = {
  name: 'CodeCoach', description: 'An AI coding tutor for software developers practising Python.',
  product_type: 'Telegram AI bot', problem_or_desire: 'Practise Python',
  value_proposition: 'Personal coding practice', known_audience: ['Software developers'],
  use_cases: ['Debugging Python'],
};
const productDraft = {
  status: 'PENDING', scan_id: 'draft-1', source_status: 'SAVED_PRODUCT', can_confirm: true,
  proposed: { ...productCard, known_audience: 'Software developers' },
};
const productImpact = {
  segments: 4, communities: 18, confirmed_communities: 2, research_ready: true,
  preview_found: true, active_telegram: true,
};

test('product card editing opens saved facts without refreshing the source or applying changes', async t => {
  const ui = await open('/workspace', { respond(call) {
    if (call.url.endsWith('/product')) return { product: productCard, voice: { versions: [] } };
    if (call.url.endsWith('/product/draft')) return productDraft;
  } }); t.after(ui.close);
  assert.match(ui.d.getElementById('product-card-summary').textContent, /Telegram AI bot/);
  assert.equal(ui.d.getElementById('product-rescan-start').textContent, 'Edit product');
  ui.d.getElementById('product-rescan-start').click(); await flush();
  const writes = mutations(ui);
  assert.equal(writes.length, 1);
  assert.ok(writes[0].url.endsWith('/product/draft'));
  assert.deepEqual(writes[0].body, { refresh_source: false });
  assert.equal(ui.d.getElementById('product-card-type').value, 'Telegram AI bot');
  ui.d.getElementById('product-rescan-cancel').click(); await flush();
  assert.equal(mutations(ui).length, 1, 'cancelling must not save or publish');
  assert.deepEqual(ui.errors, []);
});

test('changing the product description does not silently submit old audience and value as edits', async t => {
  const ui = await open('/workspace', { respond(call) {
    if (call.url.endsWith('/product')) return { product: productCard, voice: { versions: [] } };
    if (call.url.endsWith('/product/draft')) return productDraft;
    if (call.url.endsWith('/product/confirm')) return { facts_changed: true };
  } }); t.after(ui.close);
  ui.d.getElementById('product-rescan-start').click(); await flush();
  ui.d.getElementById('product-rescan-description').value = 'An AI negotiation tutor for sales managers.';
  submit(ui, 'product-rescan-form');
  assert.match(ui.d.getElementById('product-edit-impact').textContent, /analyse the new description/);
  assert.doesNotMatch(ui.d.getElementById('product-edit-impact').textContent, /Communities 0/);
  submit(ui, 'product-rescan-form'); await flush(); await flush();
  assert.equal(mutations(ui).length, 1, 'even repeated Enter must not confirm the old card');
  ui.d.getElementById('product-impact-save').click(); await flush(); await flush();
  const save = mutations(ui).find(call => call.url.endsWith('/product/confirm'));
  assert.equal(save.body.description, 'An AI negotiation tutor for sales managers.');
  assert.equal(save.body.value_proposition, undefined);
  assert.equal(save.body.known_audience, undefined);
  assert.equal(save.body.product_type, undefined);
  assert.equal(save.body.telegram_search_languages, undefined);
  assert.equal(save.body.telegram_bot_url, undefined);
  assert.equal(mutations(ui).length, 2);
  assert.deepEqual(ui.errors, []);
});

test('product impact shows current counts in Russian and saves only the reviewed proposal', async t => {
  const ui = await open('/workspace', {
    beforeScripts: w => w.localStorage.setItem('partizan-workspace-ui-language', 'ru'),
    respond(call) {
      if (call.url.endsWith('/product')) return {
        product: productCard, pending: { ...productDraft, impact: productImpact }, pending_review_current: true,
      };
      if (call.url.endsWith('/product/confirm')) return { facts_changed: true };
    },
  }); t.after(ui.close);
  const field = id => ui.d.getElementById(id);
  field('product-rescan-start').click();
  const value = field('product-rescan-value');
  const review = field('product-rescan-confirm');
  const save = field('product-impact-save');
  const impact = field('product-edit-impact');
  value.value = 'Private lessons for software engineers';
  value.dispatchEvent(new ui.w.Event('input', { bubbles: true }));
  assert.equal(review.textContent, 'Проверить изменения');
  review.click();
  assert.equal(mutations(ui).length, 0);
  assert.equal(impact.classList.contains('hidden'), false);
  assert.match(impact.textContent, /На момент подготовки черновика/);
  assert.match(impact.textContent, /Сегменты 4.*Сообщества 18.*Подтверждённые сообщества 2/);
  assert.match(impact.textContent, /следующий разрешённый поиск в Telegram обновит сегменты и план/);
  assert.match(impact.textContent, /Возможны расходы на модель/);
  assert.match(impact.textContent, /Аккаунты и история публикаций сохранятся/);
  assert.doesNotMatch(impact.textContent, /заново проанализирует/);
  assert.equal(save.textContent, 'Сохранить изменения');
  const language = field('partizan-ui-language');
  language.value = 'en';
  language.dispatchEvent(new ui.w.Event('change', {bubbles: true})); await flush();
  assert.match(impact.textContent, /next authorised Telegram search.*AI charges may apply/);
  assert.equal(save.textContent, 'Save changes');
  value.value = 'Other lessons';
  value.dispatchEvent(new ui.w.Event('input', { bubbles: true }));
  assert.equal(impact.classList.contains('hidden'), true);
  review.click();
  value.value = 'Final lessons';
  save.click();
  assert.equal(mutations(ui).length, 0, 'silent changes also require another review');
  save.click(); await flush(); await flush();
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(mutations(ui)[0].body, {scan_id: 'draft-1', name: productCard.name,
    description: productCard.description, value_proposition: 'Final lessons'});
  assert.deepEqual(ui.errors, []);
});

test('product impact resets on failure, dismissal and project switch', async t => {
  const ui = await open('/workspace', {
    fail: {'/customer/account/projects/project-1/product/confirm': 409},
    respond(call) {
      if (call.url.endsWith('/product')) return {product: productCard, pending: {
        ...productDraft, analysis: {...productCard, use_cases: ['New suggestion']},
        impact: {...productImpact, communities: null, confirmed_communities: 0},
      }};
    },
  }); t.after(ui.close);
  const field = id => ui.d.getElementById(id);
  field('product-rescan-start').click();
  const impact = field('product-edit-impact');
  submit(ui, 'product-rescan-form');
  assert.match(impact.textContent, /Confirmed communities 0/);
  assert.doesNotMatch(impact.textContent, /Communities 0|null/);
  assert.equal(mutations(ui).length, 0);
  field('product-impact-save').click(); await flush();
  assert.equal(field('product-rescan-error').classList.contains('hidden'), false);
  assert.equal(impact.classList.contains('hidden'), true);
  submit(ui, 'product-rescan-form');
  field('product-rescan-cancel').click();
  assert.equal(impact.classList.contains('hidden'), true);
  field('product-rescan-start').click();
  submit(ui, 'product-rescan-form');
  assert.equal(impact.classList.contains('hidden'), false);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading', {detail:{projectId:'other'}}));
  field('product-impact-save').click();
  assert.equal(field('product-rescan-form').classList.contains('hidden'), true);
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('the product card saves both Telegram discovery languages and can restore the previous search behavior', async t => {
  let languages = ['en'];
  const ui = await open('/workspace', {
    beforeScripts: w => w.localStorage.setItem('partizan-workspace-ui-language', 'ru'),
    respond(call) {
      if (call.url.endsWith('/product')) return { product: { ...productCard, telegram_search_languages: languages } };
      if (call.url.endsWith('/product/draft')) return {
        ...productDraft, impact: productImpact, proposed: { ...productDraft.proposed, telegram_search_languages: languages },
      };
      if (call.url.endsWith('/product/confirm')) {
        languages = call.body.telegram_search_languages;
        return { facts_changed: false };
      }
    },
  }); t.after(ui.close);
  const picker = ui.d.getElementById('product-search-languages');
  assert.equal(ui.d.getElementById('product-change-bot').classList.contains('hidden'), true);
  ui.d.getElementById('product-rescan-start').click(); await flush();
  assert.equal(picker.value, 'en');
  assert.equal(picker.options[3].textContent, 'Русский и английский');
  picker.value = 'ru,en';
  submit(ui, 'product-rescan-form'); await flush(); await flush();
  assert.deepEqual(languages, ['ru', 'en']);
  assert.match(ui.d.getElementById('product-card-summary').textContent, /RU \+ EN/);
  ui.d.getElementById('product-rescan-start').click(); await flush();
  assert.equal(picker.value, 'ru,en');
  picker.value = '';
  submit(ui, 'product-rescan-form'); await flush(); await flush();
  assert.deepEqual(languages, []);
  assert.ok(mutations(ui).every(c => !c.body.telegram_bot_url && /\/product\/(draft|confirm)$/.test(c.url)));
  assert.deepEqual(ui.errors, []);
});

test('bot correction starts blank and submits only explicit bot facts on the paused project', async t => {
  const previous = { ...project, project_type:'TELEGRAM_COMMUNITY', reference_url:'https://t.me/+PRIVATE_EXAMPLE' };
  let corrected = false;
  const ui = await open('/workspace', {query:'?project=project-1', respond(call) {
    if (call.url === '/customer/workspace/project-1' && corrected) return {
      ...fixture, project: { ...previous, reference_url:'https://t.me/codepractice_bot', launch_unlocked:true },
      autopilot: { ...fixture.autopilot, setup_complete:false },
    };
    if (call.url === '/customer/account/projects') return [{ ...previous,
      reference_url: corrected ? 'https://t.me/codepractice_bot' : previous.reference_url }];
    if (call.url.endsWith('/product')) return {
      product: productCard, can_correct_telegram_bot: !corrected, pending_review_current: false,
      pending: corrected ? null : { ...productDraft, scan_id:'stale' },
    };
    if (call.url.endsWith('/product/draft')) return { ...productDraft, impact: productImpact };
    if (call.url.endsWith('/product/confirm')) { corrected = true; return {facts_changed:true}; }
  }}); t.after(ui.close);
  const field = id => ui.d.getElementById(id);
  assert.doesNotMatch(field('project-details-link').innerHTML,/PRIVATE_EXAMPLE/);
  field('product-change-bot').click(); await flush();
  assert.equal(field('product-current-fields').disabled, true);
  assert.equal(field('product-bot-fields').disabled, false);
  assert.equal(field('product-bot-url').value, '');
  assert.equal(field('product-bot-description').value, '');
  assert.equal(field('product-bot-audience').value, '');
  assert.equal(field('product-rescan-form').checkValidity(), false);
  assert.deepEqual(mutations(ui).map(c => c.body), [{refresh_source:false}]);
  field('product-bot-url').value = '@CodePractice_bot';
  field('product-bot-name').value = 'CodePractice';
  field('product-bot-description').value = 'An interactive bot for coding exercises.';
  field('product-bot-value').value = 'Practice for interviews';
  field('product-bot-audience').value = 'Coding students';
  field('product-search-languages').value = 'ru,en';
  assert.equal(field('product-rescan-form').checkValidity(), true);
  submit(ui, 'product-rescan-form');
  assert.equal(mutations(ui).length, 1);
  assert.match(field('product-edit-impact').textContent, /project will stay paused/);
  assert.equal(field('product-impact-save').textContent, 'Save bot and replace link');
  field('product-impact-save').click(); await flush(); await flush();
  assert.deepEqual(mutations(ui)[1].body, {scan_id:'draft-1', name:'CodePractice',
    telegram_bot_url:'@CodePractice_bot', description:'An interactive bot for coding exercises.',
    known_audience:'Coding students', value_proposition:'Practice for interviews', telegram_search_languages:['ru','en']});
  assert.equal(mutations(ui).length, 2);
  assert.equal(field('project-details-type').textContent, 'Telegram bot');
  assert.equal(field('product-change-bot').classList.contains('hidden'),true);
  assert.equal(ui.calls.filter(call => call.url === '/customer/workspace/project-1').length, 2);
  assert.equal(field('resume-button').classList.contains('hidden'), true);
  assert.equal(field('paused-research-button').classList.contains('hidden'), false);
  field('paused-research-button').click(); await flush();
  assert.equal(ui.d.querySelector('.research-card').dataset.testScrolled, 'true');
  assert.equal(field('research-button').classList.contains('hidden'), false);
  assert.equal(mutations(ui).length, 2, 'opening research must not start it or resume the project');
  assert.deepEqual(ui.errors, []);
});

test('source refresh is an explicit product-card action', async t => {
  const ui = await open('/workspace', { respond(call) {
    if (call.url === '/customer/account/projects') return [{ ...project, reference_url: 'https://example.test' }];
    if (call.url.endsWith('/product')) return { product: productCard, voice: { versions: [] } };
    if (call.url.endsWith('/product/draft')) return { ...productDraft, source_status: 'PUBLIC_SOURCE_READ' };
  } }); t.after(ui.close);
  const button = ui.d.getElementById('product-card-refresh-source');
  assert.equal(button.classList.contains('hidden'), false);
  assert.equal(mutations(ui).length, 0);
  button.click(); await flush();
  assert.deepEqual(mutations(ui)[0].body, { refresh_source: true });
  assert.match(ui.d.getElementById('product-rescan-source').textContent, /Review the proposed changes/);
  submit(ui, 'product-rescan-form');
  assert.equal(ui.d.getElementById('product-edit-impact').classList.contains('hidden'), false);
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('a new project reviews its prepared product card before researching an audience', async t => {
  const ui = await open('/workspace', {
    fixture: { ...fixture, project: { ...project, understanding_confirmed: false },
      autopilot: { ...fixture.autopilot, paid_customers: 0,
        growth_balance: { ...balance, acquisition_spend_usd: 0 } } },
    respond(call) {
      if (call.url.endsWith('/product')) return { product: null, pending: productDraft, voice: { versions: [] } };
    },
  }); t.after(ui.close);
  assert.equal(ui.d.getElementById('activation-heading').textContent, 'Review your product.');
  assert.equal(ui.d.getElementById('product-rescan-form').classList.contains('hidden'), true);
  ui.d.getElementById('activation-review-product').click();
  assert.equal(ui.d.getElementById('product-rescan-form').classList.contains('hidden'), false);
  assert.equal(ui.d.querySelector('[data-tab-panel=settings]').classList.contains('hidden'), false);
  assert.equal(mutations(ui).length, 0, 'opening the prepared card must not start analysis or research');
  ui.d.getElementById('product-rescan-description').value = 'An AI negotiation tutor for sales managers.';
  submit(ui, 'product-rescan-form'); await flush();
  assert.equal(mutations(ui).length, 1, 'new product details need only their original confirmation');
  assert.ok(mutations(ui)[0].url.endsWith('/product/confirm'));
  assert.deepEqual(ui.errors, []);
});

test('landing tabs, FAQ and calculator work without any write request', async t => {
  const ui = await open('/'); t.after(ui.close);
  const { d, w } = ui;
  assert.equal(d.querySelector('#nav-account-link').textContent, 'Open workspace');
  const tabs = [...d.querySelectorAll('.kind-tabs [role=tab]')];
  tabs[1].click();
  assert.equal(tabs[1].getAttribute('aria-selected'), 'true');
  assert.match(d.querySelector('.workspace-demo').textContent, /SaaS/);
  tabs[1].dispatchEvent(new w.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
  assert.equal(tabs[2].getAttribute('aria-selected'), 'true');
  for (const tab of d.querySelectorAll('[role=tab]')) assert.ok(d.getElementById(tab.getAttribute('aria-controls')));
  const questions = d.querySelectorAll('[data-slot=accordion-trigger]');
  questions[0].click(); assert.equal(questions[0].getAttribute('aria-expanded'), 'true');
  questions[1].click(); assert.equal(questions[0].getAttribute('aria-expanded'), 'false');
  assert.equal(d.getElementById(questions[0].getAttribute('aria-controls')).hidden, true);
  const amount = d.getElementById('budget-number'); amount.value = '50'; amount.dispatchEvent(new w.Event('input'));
  assert.equal(d.querySelector('.price-total strong').textContent, '$55.00');
  const menu = d.querySelector('.menu-button'); menu.click(); assert.equal(menu.getAttribute('aria-expanded'), 'true');
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('onboarding preserves input modes, real preview payload and goal selection', async t => {
  const ui = await open('/start', { query: '?mode=describe' }); t.after(ui.close);
  const { d, w } = ui;
  assert.equal(d.getElementById('product-brief-tab').getAttribute('aria-selected'), 'true');
  const brief = 'A useful product for busy people who practise speaking.';
  d.getElementById('brief').value = brief;
  d.getElementById('product-link-tab').click();
  assert.equal(d.getElementById('brief').value, '');
  d.getElementById('product-link').value = 'https://example.test/product';
  d.getElementById('product-brief-tab').click();
  assert.equal(d.getElementById('brief').value, brief);
  assert.equal(d.getElementById('product-link').value, '');
  submit(ui, 'preview-form'); await flush();
  const preview = ui.calls.find(c => c.url === '/v1/customer-projects/preview');
  assert.deepEqual(preview.body, { brief, product_link: null });
  d.querySelector('[data-goal="Get paying customers"]').click();
  assert.equal(d.getElementById('goal').value, 'Get paying customers');
  d.querySelectorAll('.intake-step').forEach(node => node.classList.add('hidden'));
  d.getElementById('intake-budget-step').classList.remove('hidden'); await flush();
  assert.equal(d.querySelectorAll('[data-design-step]').length, 4);
  assert.equal(d.querySelector('[aria-current=step]').dataset.designStep, '2');
  assert.match(d.querySelector('[aria-current=step]').textContent, /Test budget/);
  assert.equal(mutations(ui).length, 1); assert.deepEqual(ui.errors, []);
});

test('real sign in remains available and submits to customer authentication', async t => {
  const ui = await open('/workspace', { signedOut: true }); t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('login-gate').classList.contains('hidden'), false);
  assert.equal(d.querySelector('.ws-nav').classList.contains('hidden'), true);
  d.getElementById('workspace-login-email').value = 'owner@example.test';
  d.getElementById('workspace-login-password').value = 'test-password-only';
  submit(ui, 'workspace-login-form'); await flush(); await flush();
  const request = mutations(ui).find(call => call.url === '/customer/account/login');
  assert.ok(request, `${d.getElementById('notice').textContent} ${ui.errors.map(e => e.stack)} ${JSON.stringify(ui.calls)}`);
  assert.equal(request.credentials, 'same-origin');
  assert.deepEqual(request.body, { email: 'owner@example.test', password: 'test-password-only' });
  assert.equal(d.getElementById('workspace').classList.contains('hidden'), false, d.getElementById('notice').textContent);
  assert.deepEqual(ui.errors, []);
});

test('channel controls failure does not block the authenticated workspace', async t => {
  const ui = await open('/workspace', {
    fail: { '/customer/workspace/project-1/channels': 503 },
  });
  t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('workspace').classList.contains('hidden'), false);
  assert.equal(d.getElementById('loading').classList.contains('hidden'), true);
  assert.ok(ui.calls.some(call => call.url === '/customer/workspace/project-1/channels'));
  assert.deepEqual(ui.errors, []);
});

test('core workspace failure exits the spinner and offers recovery actions', async t => {
  const ui = await open('/workspace', {
    fail: { '/customer/workspace/project-1': 503 },
  });
  t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('workspace').classList.contains('hidden'), true);
  assert.equal(d.getElementById('loading').classList.contains('hidden'), false);
  assert.equal(d.getElementById('workspace-loading-spinner').classList.contains('hidden'), true);
  assert.match(d.getElementById('workspace-loading-title').textContent, /could not open/i);
  assert.match(d.getElementById('workspace-loading-copy').textContent, /Test failure \(503\)/);
  assert.equal(d.getElementById('workspace-loading-actions').classList.contains('hidden'), false);
  assert.equal(d.getElementById('workspace-loading-retry').disabled, false);
  assert.deepEqual(ui.errors, []);
});
test('simple workspace keeps live metrics, result sections and all server channels', async t => {
  const ui = await open('/workspace'); t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('workspace').classList.contains('hidden'), false, `${d.getElementById('notice').textContent} ${ui.errors.map(e => e.stack)}`);
  assert.deepEqual([...d.querySelectorAll('.ws-nav button')].map(n => n.textContent), ['Overview', 'Review queue', 'Activity', 'Results', 'Channels', 'Strategy', 'Product brief', 'Project settings', 'Growth balance', 'More']);
  assert.deepEqual([...d.querySelectorAll('.ws-summary strong')].map(n => n.textContent), ['—', '$46.20', '—']);
  assert.equal(d.querySelector('.growth-budget strong').textContent, '$53.80');
  assert.equal(d.getElementById('design-project-name').textContent, project.name);
  assert.ok(d.getElementById('new-project-button'));
  d.querySelector('.ws-nav [data-tab=activity]').click(); await flush();
  d.querySelector('#design-results-nav [data-design-result=research]').click(); await flush();
  assert.equal(d.querySelector('.research-card').hasAttribute('data-design-hidden'), false);
  d.getElementById('autoresearch-tab').click(); await flush();
  assert.equal(d.getElementById('autoresearch-panel').classList.contains('hidden'), false);
  assert.equal(d.querySelector('.ws-nav [data-workspace-section=strategy]').getAttribute('aria-current'), 'page');
  d.querySelector('#design-results-nav [data-design-result=history]').click(); await flush();
  assert.equal(d.querySelector('.experiments-card').hasAttribute('data-design-hidden'), false);
  assert.equal(d.getElementById('autoresearch-panel').classList.contains('hidden'), true);
  d.querySelector('.ws-nav [data-tab=channels]').click(); await flush();
  assert.ok(d.querySelector('[data-design-manage=ANOTHER_SURFACE]'));
  d.querySelector('[data-design-manage=ANOTHER_SURFACE]').click();
  assert.equal(d.getElementById('design-channel-details').open, true);
  assert.equal(d.activeElement.dataset.platform, 'ANOTHER_SURFACE');
  d.getElementById('design-add-funds').click(); await flush();
  assert.equal(d.querySelector('[data-tab-panel=settings]').classList.contains('hidden'), false);
  assert.equal(d.getElementById('design-budget').open, true);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
  const ids = [...d.querySelectorAll('[id]')].map(n => n.id);
  assert.equal(ids.length, new Set(ids).size, 'rearranging the live UI must not duplicate IDs');
});

test('review opens the exact prepared action without confirming or publishing it', async t => {
  const prepared = { action_id: 'action-1', action_status: 'PREPARED', customer_publish_confirmed: false, operator_approval_required: true, draft_title: 'Useful practice', content_text: 'Exact prepared copy with a real call to action.', context_text: 'Relevant conversation context.', target_url: 'https://t.me/example_test/123', source_url: 'https://example.test/evidence', source_title: 'Source evidence' };
  const ui = await open('/workspace', { respond(call) {
    if (call.url.endsWith('/starting-move/draft')) return { platform: 'TELEGRAM', review_status: 'ACCEPTED' };
    if (call.url.endsWith('/starting-move/setup')) return { platform: 'TELEGRAM', channel_label: 'Telegram', state: 'READY_FOR_HANDOFF' };
    if (call.url.endsWith('/starting-move/execution-request')) return { status: 'ACTION_PREPARED' };
    if (call.url.endsWith('/starting-move/execution-request/prepared-action')) return prepared;
    if (call.url.endsWith('/starting-move/execution-request/confirmation')) return { ...prepared, customer_publish_confirmed: true };
  } }); t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('design-review').textContent, 'Review exact action →');
  d.getElementById('design-review').click();
  assert.equal(d.getElementById('design-next-dialog').open, true);
  assert.match(d.getElementById('design-next-content').textContent, /Exact prepared copy with a real call to action/);
  assert.ok(d.querySelector('#design-next-content a[href="https://t.me/example_test/123"]'));
  assert.equal(mutations(ui).length, 0, 'opening review must be read-only');
  d.getElementById('execution-confirm-submit').click(); await flush();
  assert.equal(mutations(ui).length, 1);
  assert.match(mutations(ui)[0].url, /\/execution-request\/confirmation$/);
  assert.equal(ui.calls.some(call => /\/(publish|execute|approve)$/.test(call.url)), false);
  assert.deepEqual(ui.errors, []);
});

for (const publisherMode of ['MANUAL', 'CLIENT_OWNED']) {
  test(`prepared community draft is readable without publishing in ${publisherMode} mode`, async t => {
    const action = {
      action_id: 'draft-1', experiment_id: 'experiment-1', platform: 'TELEGRAM',
      action_type: 'COMMENT', action_status: 'PREPARED', experiment_status: 'DRAFT',
      publisher_mode: publisherMode, opportunity_title: 'Example community',
      target_url: 'https://t.me/example/2148', content_text: '<Draft> & exact text',
    };
    const ui = await open('/workspace', {
      query: '?project=project-1',
      respond: call => call.url.endsWith('/community-actions') ? [action]
        : call.url.endsWith('/channels') ? [{ ...channels[0], publisher_mode: publisherMode }]
          : undefined,
    });
    t.after(ui.close);
    const view = ui.d.querySelector('#community-action-inbox [data-review-community-action="draft-1"]');
    assert.ok(view, 'prepared draft must offer a view action');
    assert.equal(view.textContent, 'Review comment');
    view.click();
    assert.equal(ui.d.querySelector('#community-action-review pre').textContent, action.content_text);
    assert.equal(ui.d.querySelector('#community-action-review a').href, action.target_url);
    assert.match(ui.d.getElementById('community-action-review-label').textContent, /Telegram/);
    assert.equal(ui.d.getElementById('community-action-title').textContent, 'Review comment');
    const confirm = ui.d.getElementById('community-action-confirm');
    const publish = ui.d.getElementById('community-action-publish');
    assert.equal(confirm.disabled, true);
    assert.equal(ui.d.getElementById('community-action-confirm-label').hidden, true);
    assert.equal(ui.w.getComputedStyle(ui.d.getElementById('community-action-confirm-label')).display, 'none');
    assert.equal(publish.hidden, true);
    assert.equal(publish.disabled, true);
    // Even a synthetic checkbox/button event must not turn viewing into a send.
    confirm.checked = true;
    confirm.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
    assert.equal(publish.disabled, true);
    publish.dispatchEvent(new ui.w.MouseEvent('click', { bubbles: true }));
    await flush();
    assert.deepEqual(mutations(ui), []);
    assert.deepEqual(ui.errors, []);
  });
}

test('approved community review keeps exact-content confirmation after draft preview', async t => {
  const base = { platform: 'TELEGRAM', action_type: 'COMMENT', publisher_mode: 'CLIENT_OWNED', review_publish_allowed: true, opportunity_title: 'Example', target_url: 'https://t.me/example/2148' };
  const ui = await open('/workspace', {
    query: '?project=project-1',
    respond: call => call.url.endsWith('/community-actions') ? [
      { ...base, action_id: 'draft-1', action_status: 'PREPARED', content_text: 'Unapproved draft' },
      { ...base, action_id: 'approved-1', action_status: 'APPROVED', content_text: 'Approved exact content' },
    ] : call.url.endsWith('/channels') ? [{ ...channels[0], publisher_mode: 'CLIENT_OWNED' }] : undefined,
  });
  t.after(ui.close);
  ui.d.querySelector('[data-review-community-action="draft-1"]').click();
  ui.d.querySelector('[data-close-community-action]').click();
  ui.d.querySelector('[data-review-community-action="approved-1"]').click();
  const confirm = ui.d.getElementById('community-action-confirm');
  const publish = ui.d.getElementById('community-action-publish');
  assert.equal(confirm.disabled, false);
  assert.equal(confirm.checked, false);
  assert.equal(ui.d.getElementById('community-action-confirm-label').hidden, false);
  assert.notEqual(ui.w.getComputedStyle(ui.d.getElementById('community-action-confirm-label')).display, 'none');
  assert.equal(publish.hidden, false);
  assert.equal(publish.disabled, true);
  confirm.checked = true;
  confirm.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  assert.equal(publish.disabled, false);
  publish.click();
  await flush();
  const sends = mutations(ui).filter(call => call.url.endsWith('/publish'));
  assert.equal(sends.length, 1);
  assert.equal(sends[0].url, '/customer/workspace/project-1/telegram/actions/approved-1/publish');
  assert.deepEqual(sends[0].body, {
    confirm_publish: true, expected_target_url: base.target_url,
    expected_content_text: 'Approved exact content',
  });
  assert.deepEqual(ui.errors, []);
});

test('Home reviews and explicitly publishes one prepared comment while automation stays paused', async t => {
  const action = { action_id: 'home-draft', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'PREPARED',
    publisher_mode: 'MANUAL', review_publish_allowed: true, opportunity_title: 'A real community',
    target_url: 'https://t.me/example/2148', content_text: '<Exact> saved comment & text' };
  const ui = await open('/workspace', { query: '?project=project-1', respond(call) {
    if (call.url.endsWith('/community-actions')) return [action];
    if (call.url.endsWith('/channels')) return [{ ...channels[0], mode: 'OFF', publisher_mode: 'CLIENT_OWNED' }];
    if (call.url.endsWith('/publish')) {
      action.action_status = 'EXECUTED';
      return { outcome: 'EXECUTED', executed_url: 'https://t.me/example/2148?comment=77' };
    }
  } }); t.after(ui.close);
  const { d, w } = ui;
  const home = d.getElementById('design-review');
  assert.equal(home.disabled, false);
  assert.equal(home.textContent, 'Review comment →');
  assert.equal(d.getElementById('design-next-title').textContent, action.opportunity_title);
  assert.equal(d.getElementById('design-next-copy').textContent, action.content_text);
  home.click();
  assert.equal(d.getElementById('design-next-dialog').open, false);
  assert.equal(d.querySelector('#community-action-review pre').textContent, action.content_text);
  assert.match(d.getElementById('community-action-policy-note').textContent, /including any pause/);
  assert.equal(mutations(ui).length, 0);
  const send = d.getElementById('community-action-publish');
  send.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  assert.equal(mutations(ui).length, 0, 'an unchecked confirmation cannot send');
  const confirm = d.getElementById('community-action-confirm');
  confirm.checked = true; confirm.dispatchEvent(new w.Event('change', { bubbles: true }));
  send.click(); send.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await flush(); await flush();
  assert.equal(mutations(ui).length, 1, 'double click must not send twice or activate automation');
  assert.deepEqual(mutations(ui)[0].body, { confirm_publish: true, confirm_approval: true,
    expected_target_url: action.target_url, expected_content_text: action.content_text });
  assert.ok(d.querySelector('#community-action-result a[href="https://t.me/example/2148?comment=77"]'));
  assert.equal(send.hidden, true);
  assert.equal(d.getElementById('community-action-title').textContent, 'Comment published');
  assert.equal(d.getElementById('community-action-done').hidden, false);
  assert.equal(d.activeElement, d.getElementById('community-action-done'));
  assert.equal(d.getElementById('community-action-close').hidden, true);
  assert.equal(d.getElementById('community-action-policy-note').hidden, true);
  assert.equal(d.querySelectorAll('#community-action-modal [data-close-community-action]:not([hidden])').length, 1);
  assert.equal(d.getElementById('design-recent-title').textContent, 'Comment published');
  assert.equal(home.hasAttribute('data-review-community-action'), false, 'executed draft must leave Home review');
  assert.deepEqual(ui.errors, []);
});

test('blocked draft stays readable with an explanation and no publish action', async t => {
  const action = { action_id: 'blocked', platform: 'TELEGRAM', action_status: 'PREPARED',
    review_queue_eligible: true, review_publish_allowed: false,
    review_publish_blocker: 'Connect your Telegram account in channel settings to publish.',
    opportunity_title: 'Saved draft', target_url: 'https://t.me/example/2148', content_text: 'Exact saved text' };
  const ui = await open('/workspace', { query: '?project=project-1', respond: call =>
    call.url.endsWith('/community-actions') ? [action] : undefined }); t.after(ui.close);
  ui.d.getElementById('workspace-next-review-open').click();
  assert.equal(ui.d.getElementById('community-action-policy-note').textContent, action.review_publish_blocker);
  assert.equal(ui.d.getElementById('community-action-publish').hidden, true);
  assert.equal(ui.d.getElementById('community-action-setup').hidden, false);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('publish rejection stays beside the draft and clears exact-content confirmation', async t => {
  const action = { action_id: 'rejected', platform: 'TELEGRAM', action_status: 'PREPARED',
    review_publish_allowed: true, opportunity_title: 'Saved draft', target_url: 'https://t.me/example/2148', content_text: 'Exact saved text' };
  const ui = await open('/workspace', { query: '?project=project-1',
    fail: { '/customer/workspace/project-1/telegram/actions/rejected/publish': 409 },
    respond: call => call.url.endsWith('/community-actions') ? [action]
      : call.url.endsWith('/channels') ? [{ ...channels[0], publisher_mode: 'CLIENT_OWNED' }] : undefined,
  }); t.after(ui.close);
  ui.d.getElementById('design-review').click();
  const confirm = ui.d.getElementById('community-action-confirm');
  confirm.checked = true; confirm.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  ui.d.getElementById('community-action-publish').click(); await flush();
  assert.match(ui.d.getElementById('community-action-result').textContent, /409/);
  assert.equal(confirm.checked, false);
  assert.equal(ui.d.getElementById('community-action-publish').disabled, true);
  assert.equal(ui.d.getElementById('community-action-modal').classList.contains('hidden'), false);
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('an inconclusive observation does not claim the published message is still present', async t => {
  const action = { action_id: 'observed', platform: 'TELEGRAM', action_status: 'EXECUTED',
    opportunity_title: 'Published comment', content_text: 'Exact text', removals: 0,
    observation_checked_at: '2026-11-26T18:00:00Z', observation_state: 'UNKNOWN' };
  const ui = await open('/workspace', { query: '?project=project-1', respond: call =>
    call.url.endsWith('/community-actions') ? [action] : undefined }); t.after(ui.close);
  const card = ui.d.getElementById('community-action-inbox').textContent;
  assert.match(card, /Observation available/);
  assert.doesNotMatch(card, /not removed|still present/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});


test('paused Home hides worker diagnostics and offers activity without mutation', async t => {
  const data = structuredClone(fixture);
  data.autopilot.recent_decisions = [{ outcome: 'SKIPPED', reasons: ['DRAFT/APPROVED experiment requires resolution'] }];
  data.autopilot.running_experiments = [{ experiment_id: 'e1', platform: 'TELEGRAM', action_type: 'COMMENT', status: 'RUNNING', action_status: 'EXECUTED' }];
  const ui = await open('/workspace', { fixture: data }); t.after(ui.close);
  // Isolate the established-project Home state, rather than the first-project setup card.
  ['activation-card','execution-request-card','channel-choice-card'].forEach(id => ui.d.getElementById(id)?.classList.add('hidden'));
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:community-actions-rendered')); await flush();
  assert.equal(ui.d.getElementById('design-next-title').textContent, 'Partizan is paused');
  assert.equal(ui.d.getElementById('workspace-status').textContent, 'Partizan is paused.');
  assert.match(ui.d.getElementById('current-work').textContent, /Published · collecting results/);
  assert.doesNotMatch(ui.d.querySelector('.ws-recent').textContent, /SKIPPED|DRAFT\/APPROVED/);
  const view = ui.d.getElementById('design-review');
  assert.equal(view.textContent, 'View activity →');
  assert.equal(view.disabled, false); view.click(); await flush();
  assert.equal(ui.d.getElementById('design-next-dialog').open, false);
  assert.equal(ui.d.querySelector('[data-design-result="history"]').getAttribute('aria-current'), 'page');
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('review closes with Escape and returns focus without approving', async t => {
  const action = { action_id: 'escape', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'PREPARED', review_publish_allowed: true, opportunity_title: 'A long community title '.repeat(8), target_url: 'https://t.me/example/42', content_text: 'Exact message' };
  const ui = await open('/workspace', { respond: call => call.url.endsWith('/community-actions') ? [action] : call.url.endsWith('/channels') ? [{ ...channels[0], publisher_mode: 'CLIENT_OWNED' }] : undefined }); t.after(ui.close);
  const opener = ui.d.getElementById('design-review'); opener.focus(); opener.click();
  const modal = ui.d.getElementById('community-action-modal');
  assert.equal(ui.d.getElementById('community-action-title').textContent, 'Review comment');
  assert.equal(modal.querySelectorAll('[data-close-community-action]:not([hidden])').length, 1);
  assert.equal(modal.textContent.includes('Cancel'), false);
  modal.dispatchEvent(new ui.w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(modal.classList.contains('hidden'), true);
  assert.equal(ui.d.activeElement, opener);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('uncertain receipt offers checking rather than a successful publication or another send', async t => {
  const action = { action_id: 'uncertain', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'PREPARED', review_publish_allowed: true, opportunity_title: 'Example', target_url: 'https://t.me/example/42', content_text: 'Exact message' };
  const ui = await open('/workspace', { respond(call) {
    if (call.url.endsWith('/community-actions')) return [action];
    if (call.url.endsWith('/channels')) return [{ ...channels[0], publisher_mode: 'CLIENT_OWNED' }];
    if (call.url.endsWith('/publish')) return { outcome: 'UNKNOWN' };
  }}); t.after(ui.close);
  ui.d.getElementById('design-review').click();
  const confirm = ui.d.getElementById('community-action-confirm'); confirm.checked = true; confirm.dispatchEvent(new ui.w.Event('change', { bubbles: true }));
  ui.d.getElementById('community-action-publish').click(); await flush(); await flush();
  assert.equal(ui.d.getElementById('community-action-title').textContent, 'Check publication status');
  assert.equal(ui.d.getElementById('community-action-result').classList.contains('community-action-success'), false);
  assert.equal(ui.d.getElementById('community-action-result').querySelector('a'), null);
  assert.equal(ui.d.getElementById('community-action-publish').hidden, true);
  assert.equal(mutations(ui).length, 1); assert.deepEqual(ui.errors, []);
});


test('published history opens the receipt without resending or observing', async t => {
  const action = { action_id: 'sent', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'EXECUTED', execution_outcome: 'EXECUTED', executed_url: 'https://t.me/example/42?comment=77', opportunity_title: 'Community', content_text: 'Published text' };
  const ui = await open('/workspace', { respond: call => call.url.endsWith('/community-actions') ? [action] : undefined }); t.after(ui.close);
  const button = ui.d.querySelector('[data-review-community-action="sent"]'); assert.ok(button);
  button.click();
  assert.equal(ui.d.getElementById('community-action-title').textContent, 'Comment published');
  assert.equal(ui.d.getElementById('community-action-publish').hidden, true);
  assert.equal(ui.d.getElementById('community-action-policy-note').hidden, true);
  assert.equal(ui.d.getElementById('community-action-setup').hidden, true);
  assert.equal(ui.d.querySelector('#community-action-result a').href, action.executed_url);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('History distinguishes actions and joins Progress by experiment without dropping records', async t => {
  const actions = [
    { action_id: 'old', experiment_id: 'e1', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'EXECUTED', opportunity_title: 'Same community', target_url: 'https://t.me/example/41', content_text: 'Published comment', execution_at: '2026-11-26T09:00:00Z', executed_url: 'https://t.me/example/41?comment=1' },
    { action_id: 'draft', experiment_id: 'e2', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'PREPARED', opportunity_title: 'Same community', target_url: 'https://t.me/example/42', content_text: 'New exact draft <script>alert(1)</script>', prepared_at: '2026-11-27T10:20:00Z' },
    { action_id: 'legacy', experiment_id: 'e3', platform: 'TELEGRAM', action_type: 'STANDALONE_POST', action_status: 'PREPARED', opportunity_title: 'Group', target_url: 'javascript:alert(1)', content_text: 'Legacy text', prepared_at: 'invalid date' },
  ];
  const data = structuredClone(fixture);
  data.autopilot.running_experiments = [{ experiment_id: 'e1', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'EXECUTED', status: 'RUNNING' }];
  data.autopilot.waiting_experiments = [{ experiment_id: 'e2', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'PREPARED', status: 'DRAFT' }, { experiment_id: 'paid', platform: 'INSTAGRAM', action_type: 'PAID_AD', status: 'DRAFT' }];
  const ui = await open('/workspace', { fixture: data, respond: call => call.url.endsWith('/community-actions') ? actions : undefined }); t.after(ui.close);
  ui.d.querySelector('[data-design-result="history"]').click(); await flush();
  const cards = [...ui.d.querySelectorAll('.community-action-card')];
  assert.equal(cards.length, 3, 'UI must preserve distinct saved records');
  assert.match(cards[0].textContent, /New exact draft/);
  assert.match(cards[0].textContent, /Draft ready/);
  assert.ok(cards[0].querySelector('a[href="https://t.me/example/42"]'));
  assert.equal(cards[0].querySelector('script'), null);
  assert.match(cards[1].textContent, /Published/);
  assert.doesNotMatch(cards[1].textContent, /0 replies|not removed/);
  assert.match(cards[2].textContent, /Date not recorded/);
  assert.equal(cards[2].querySelector('a'), null, 'untrusted target protocol must not become clickable');
  assert.match(ui.d.querySelector('#current-work [data-experiment-id="e2"]').textContent, /Same community.*Draft ready.*New exact draft/s);
  assert.equal(ui.d.querySelector('#experiments [data-experiment-id="e2"]').hidden, true);
  assert.equal(ui.d.querySelector('#experiments [data-experiment-id="paid"]').hidden, false);
  const detail = cards[0].querySelector('details');
  detail.querySelector('summary').click();
  assert.equal(detail.open, true);
  assert.equal(ui.d.querySelector('.history-diagnostics').open, false);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Progress keeps distinguishable fallback tests when community history cannot load', async t => {
  const data = structuredClone(fixture);
  data.autopilot.waiting_experiments = ['test-one', 'test-two'].map(experiment_id => ({ experiment_id, platform: 'TELEGRAM', action_type: 'COMMENT', status: 'DRAFT' }));
  const ui = await open('/workspace', { fixture: data, fail: { '/customer/workspace/project-1/community-actions': 503 } }); t.after(ui.close);
  const rows = [...ui.d.querySelectorAll('#current-work > div')];
  assert.notEqual(rows[0].textContent, rows[1].textContent);
  assert.equal(ui.d.querySelectorAll('#experiments > div:not([hidden])').length, 2);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Telegram sources use registry decisions, preserve old snapshots and switch tabs without writes', async t => {
  const rows = [
    { community_id: 'confirmed', title: 'ATMOSPHERE <script>bad()</script>', handle: 'a_sfera', community_url: 'https://t.me/a_sfera', audience_decision: 'CONFIRMED', last_post_url: 'https://t.me/a_sfera/2148', last_checked_at: '2026-11-27T09:00:00Z', snapshot_state: 'CHECKED' },
    { community_id: 'older', title: 'Bizarre Club', handle: 'bizarreclubmsk', community_url: 'https://t.me/bizarreclubmsk', audience_decision: 'CONFIRMED', last_post_url: 'https://t.me/bizarreclubmsk/8706', last_checked_at: '2026-11-24T09:00:00Z', snapshot_state: 'OLDER' },
    { community_id: 'excluded', title: 'CryptoJobsList', audience_decision: 'REJECTED', decision_detail: 'Rejected by you', community_url: 'javascript:bad()' },
  ];
  const ui = await open('/workspace', { query: '?project=project-1', respond: call => call.url.endsWith('/telegram-communities') ? rows : undefined }); t.after(ui.close);
  ui.d.querySelector('#design-results-nav [data-design-result="research"]').click(); await flush();
  const panel = ui.d.getElementById('telegram-communities-panel');
  assert.equal(panel.dataset.designGroup, 'research');
  assert.equal(panel.querySelector('.tg-community-run-state').textContent, 'Search paused');
  const saved = ui.d.getElementById('tg-saved-list');
  assert.equal(saved.querySelectorAll('.tg-community-card').length, 2);
  assert.ok(saved.querySelector('a[href="https://t.me/a_sfera/2148"]'));
  assert.equal(saved.querySelector('script'), null);
  assert.doesNotMatch(saved.textContent, /CryptoJobsList/);
  assert.match(saved.querySelector('[data-community-id="older"]').textContent, /Freshness not confirmed/);
  ui.d.getElementById('tg-excluded-tab').click();
  assert.equal(saved.hidden, true);
  const excluded = ui.d.getElementById('tg-excluded-list');
  assert.equal(excluded.hidden, false);
  assert.match(excluded.textContent, /CryptoJobsList.*Rejected by you/s);
  assert.equal(excluded.querySelector('a'), null);
  ui.d.getElementById('tg-saved-tab').click();
  assert.equal(saved.hidden, false);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Telegram registry separates message language, source time and account access in both locales', async t => {
  const item = {
    community_id:'pending', title:'Книжный клуб', handle:'book_club', community_url:'https://t.me/book_club',
    audience_decision:'UNKNOWN', snapshot_state:'UNVERIFIED', last_message_language:'en',
    last_checked_at:'2026-12-20T16:56:00Z', write_access_checked_at:'2026-12-21T11:05:00Z',
    write_access_state:'RECHECK_REQUIRED', write_access_failure:'COMMUNITY_UNAVAILABLE',
  };
  const rows = [item, {...item, community_id:'other', last_message_language:'<bad-code>',
    write_access_checked_at:null, write_access_failure:'<bad-reason>'}];
  const ui = await open('/workspace', { query:'?project=project-1',
    respond:call => call.url.endsWith('/telegram-communities') ? rows : undefined,
  }); t.after(ui.close);
  const {d,w} = ui;
  const card = d.querySelector('[data-community-id="pending"]');
  const other = d.querySelector('[data-community-id="other"]');
  assert.match(card.textContent, /Needs audience verification/);
  assert.match(card.textContent, /Last source check · 20 Dec 2026.*19:56 MSK/);
  assert.match(card.textContent, /Estimated language of the last saved message · EN/);
  assert.match(card.textContent, /Last access check · 21 Dec 2026.*14:05 MSK/);
  assert.match(card.textContent, /could not open the community or its discussion/);
  assert.equal(card.querySelector('.tg-community-post a'), null);
  assert.match(other.textContent, /last saved message · unknown/);
  assert.doesNotMatch(other.innerHTML, /bad-code|bad-reason|Last access check/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(card.textContent, /Последняя проверка источника · 20 дек.*19:56 МСК/);
  assert.match(card.textContent, /Вероятный язык последнего сохранённого сообщения · EN/);
  assert.match(card.textContent, /Последняя проверка доступа · 21 дек.*14:05 МСК/);
  assert.match(card.textContent, /не смог открыть сообщество или обсуждение/);
  assert.match(other.textContent, /последнего сохранённого сообщения · не определён/);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('Telegram group cards explain size, activity and language even without writing access', async t => {
  const group = {
    community_url:'https://t.me/public_club', handle:'public_club', title:'Public club',
    audience_decision:'CONFIRMED', last_checked_at:'2026-12-21T17:10:00Z',
    write_access_state:'JOIN_REQUIRED', write_access_checked_at:'2026-12-21T17:11:00Z',
    snapshot_state:'CHECKED', standalone_target_url:'https://t.me/public_club',
  };
  const rows = [
    {...group, community_id:'tiny', member_count:5, last_activity_at:'2026-12-20T12:00:00Z',
      group_language:'uk', last_message_language:'uk', group_language_matches:false,
      group_suitability:'TOO_SMALL', group_min_members:20},
    {...group, community_id:'old', member_count:100, last_activity_at:'2023-06-12T09:15:00Z',
      group_suitability:'INACTIVE', group_activity_days:14, write_access_state:'BLOCKED'},
    {...group, community_id:'missing', member_count:false, group_suitability:'SIZE_UNKNOWN',
      group_language:'<private-language>', last_activity_at:'<private-date>'},
    {...group, community_id:'valid', member_count:50, group_suitability:'ELIGIBLE',
      group_language:'en', last_message_language:'uk', write_access_state:'READY'},
  ];
  const ui = await open('/workspace', {query:'?project=project-1',
    respond:call => call.url.endsWith('/telegram-communities') ? rows : undefined,
  }); t.after(ui.close);
  const {d,w} = ui;
  const card = key => d.querySelector(`[data-community-id="${key}"]`);
  assert.match(card('tiny').textContent, /Members · 5 · Discussion language · Ukrainian/);
  assert.match(card('tiny').textContent, /Fewer than 20 members.*outside the project selection.*on hold/);
  assert.match(card('tiny').textContent, /Join needed/);
  assert.match(card('old').textContent, /Last meaningful message · 12 Jun 2023.*12:15 MSK/);
  assert.match(card('old').textContent, /Last source check · 21 Dec 2026.*20:10 MSK/);
  assert.match(card('old').textContent, /No meaningful messages in the last 14 days.*Writing blocked/s);
  assert.match(card('missing').textContent, /Members · unknown.*Discussion language · unknown/);
  assert.match(card('missing').textContent, /Last meaningful message · unknown/);
  assert.doesNotMatch(card('missing').innerHTML, /private-|Members · 0/);
  for (const id of ['tiny','old','missing']) {
    assert.equal(card(id).querySelector('.tg-community-post a'), null);
    assert.doesNotMatch(card(id).textContent, /No saved public post|can be addressed/);
  }
  assert.ok(card('valid').querySelector('.tg-community-post a'));
  assert.match(card('valid').textContent, /Discussion language · English.*last saved message · UK/s);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(card('tiny').textContent, /Участники · 5 · Язык обсуждения · украинский/);
  assert.match(card('tiny').textContent, /меньше 20 участников.*в выбранные языки проекта.*не вступаем и не пишем/);
  assert.match(card('old').textContent, /Последнее содержательное сообщение · 12 июн.*2023.*12:15 МСК/);
  assert.match(card('old').textContent, /За последние 14 дней в группе нет содержательных сообщений/);
  assert.match(card('missing').textContent, /Участники · нет данных.*Язык обсуждения · не определён/);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('a failing Telegram registry read never revives the previous contents as active sources', async t => {
  const ui = await open('/workspace', { query: '?project=project-1', fail: { '/customer/workspace/project-1/telegram-communities': 503 } }); t.after(ui.close);
  assert.match(ui.d.getElementById('tg-saved-list').textContent, /temporarily unavailable/);
  assert.match(ui.d.getElementById('tg-excluded-list').textContent, /temporarily unavailable/);
  assert.equal(ui.d.querySelectorAll('#telegram-communities-panel .tg-community-card').length, 0);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('fresh standalone Telegram groups show checked access without implying a prepared message', async t => {
  const group = { platform: 'TELEGRAM', kind: 'STANDALONE_POST', title: 'Ready example group', url: 'https://t.me/example_group', status: 'ACTIVE', freshness: 'FRESH', publishability: 'READY', rationale: 'Matched audience', recommended_action: 'Preflight this Telegram community before drafting a standalone post.', publishability_detail: 'Telegram publisher preflight: READY' };
  const historical = [
    { ...group, title: 'Join needed group', url: 'https://t.me/join_needed', publishability: 'JOIN_REQUIRED' },
    { ...group, title: 'Stale group', url: 'https://t.me/stale_group', status: 'STALE', freshness: 'STALE' },
    { ...group, title: 'Saved comment', url: 'https://t.me/example_channel/12', kind: 'COMMENT', status: 'PUBLISHED' },
  ];
  const registry = { community_id: 'current-group', title: group.title, handle: 'example_group', community_url: group.url, audience_decision: 'CONFIRMED', standalone_target_url: group.url, snapshot_state: 'CHECKED', write_access_state: 'READY' };
  const ui = await open('/workspace', { query: '?project=project-1', respond: call => {
    if (call.url.endsWith('/live-opportunities')) return [group, ...historical];
    if (call.url.endsWith('/telegram-communities')) return [registry];
  } }); t.after(ui.close);

  const panel = ui.d.getElementById('live-opportunities-panel');
  assert.equal(panel.querySelector('.live-opportunities-count').textContent, '1 active');
  const active = panel.querySelector('.live-opportunities-list > .live-opportunity');
  assert.match(active.textContent, /Group message/);
  assert.match(active.textContent, /Write access was confirmed/);
  assert.doesNotMatch(active.textContent, /Ready to publish|Preflight this Telegram community|preflight: READY/);
  assert.equal(active.querySelector('a').href, group.url);
  assert.equal(panel.querySelectorAll('.live-opportunities-history .live-opportunity').length, 3);
  assert.doesNotMatch(panel.querySelector('.live-opportunities-history').textContent, /Ready example group/);

  const target = ui.d.querySelector('[data-community-id="current-group"] .tg-community-post');
  assert.match(target.textContent, /Standalone group message/);
  assert.doesNotMatch(target.textContent, /No saved public post|Freshness not confirmed/);
  assert.equal(target.querySelector('a').href, group.url);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('restored previous-plan text opens from history without approval or publishing', async t => {
  const action = { action_id: 'archived-action', experiment_id: 'old-test', platform: 'TELEGRAM',
    action_type: 'COMMENT', action_status: 'APPROVED', publisher_mode: 'CLIENT_OWNED',
    opportunity_title: 'Telegram saved action', target_url: 'https://t.me/example/2089',
    content_text: 'The exact older saved text', prepared_at: null, review_queue_eligible: false, saved_from_previous_plan: true,
    review_publish_allowed: false,
    review_publish_blocker: 'Apply the reviewed Telegram profile before publishing.' };
  const data = acquisitionFixture();
  data.autopilot.waiting_experiments = [{ experiment_id: 'old-test', platform: 'TELEGRAM',
    action_type: 'COMMENT', action_status: 'APPROVED', status: 'DRAFT' }];
  const ui = await open('/workspace', { fixture: data, respond: call => {
    if (call.url.endsWith('/community-actions')) return [action];
    if (call.url.endsWith('/channels')) return manageChannels();
  } }); t.after(ui.close);
  assert.doesNotMatch(ui.d.getElementById('home-review-tools').textContent, /saved drafts?/i);
  ui.d.querySelector('.ws-nav [data-workspace-section=review]').click(); await flush();
  const queue = ui.d.getElementById('workspace-review-queue');
  assert.match(queue.textContent, /No drafts need your review/);
  queue.querySelector('[data-task-search-details]').click(); await flush();
  assert.match(ui.w.location.hash, /#\/activity\/progress\?/);
  ui.d.querySelector('.ws-nav [data-workspace-section=activity]').click(); await flush();
  ui.d.querySelector('[data-design-result="history"]').click(); await flush();
  const card = ui.d.querySelector('#community-action-inbox .community-action-card');
  assert.ok(card);
  assert.match(card.textContent, /The exact older saved text/);
  assert.match(card.textContent, /Date not recorded/);
  assert.match(card.querySelector('.community-action-status').textContent, /Saved draft.*Previous plan/);
  assert.doesNotMatch(card.textContent, /Ready to publish|Review & publish/);
  assert.equal(ui.d.querySelector('#experiments [data-experiment-id="old-test"]').hidden, true);
  const viewDraft = card.querySelector('[data-review-community-action]');
  assert.equal(viewDraft.textContent, 'View draft');
  assert.equal(card.querySelectorAll('button, summary').length, 1);
  viewDraft.click();
  assert.equal(ui.d.querySelector('#community-action-review pre').textContent, action.content_text);
  assert.match(ui.d.getElementById('community-action-policy-note').textContent, /belongs to a previous plan/);
  assert.equal(ui.d.getElementById('community-action-publish').hidden, true);
  assert.equal(ui.d.getElementById('community-action-confirm-label').hidden, true);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('outcome-first Home shows unknown measurement instead of legacy zeroes and prioritizes live review without exposing draft copy', async t => {
  const data = structuredClone(fixture);
  data.autopilot.paid_customers = 0;
  data.autopilot.autopilot_status = 'ACTIVE';
  data.growth_results = { measurement_state: 'NO_DATA', paid_customers: null, daily_customers: [] };
  const action = { action_id: 'manual-draft', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'PREPARED',
    review_publish_allowed: true, opportunity_title: 'A very long community title '.repeat(15),
    target_url: 'https://t.me/example/2148', content_text: 'PRIVATE SAVED DRAFT' };
  const ui = await open('/workspace', { fixture: data, respond: call =>
    call.url.endsWith('/community-actions') ? [action] : undefined }); t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('growth-customers').textContent, '—');
  assert.equal(d.getElementById('growth-cac').textContent, '—');
  assert.match(d.getElementById('growth-daily').textContent, /No payment data/);
  assert.equal(d.querySelectorAll('.growth-bar').length, 0);
  assert.doesNotMatch(d.getElementById('growth-dashboard').textContent, /PRIVATE SAVED DRAFT/);
  assert.equal(d.getElementById('home-review-tools').open, false);
  assert.equal(d.getElementById('home-review-tools').hidden, true);
  assert.equal(d.getElementById('workspace-next-review').hidden, false);
  assert.equal(d.getElementById('task-review-badge').textContent, '1');
  assert.match(d.getElementById('growth-run-copy').textContent, /not confirmed/);
  assert.doesNotMatch(d.getElementById('growth-channels').textContent, /automatically|execution ready/);
  d.getElementById('workspace-next-review-open').click();
  assert.match(d.getElementById('community-action-review').textContent, /PRIVATE SAVED DRAFT/);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Home renders recorded daily customers and uses the same total-cost numerator for spending and customer cost', async t => {
  const data = structuredClone(fixture);
  data.growth_results = { measurement_state: 'OBSERVED', paid_customers: 2,
    daily_customers: Array.from({ length: 7 }, (_, index) => ({ day: `2026-11-${21 + index}`, customers: index === 6 ? 2 : 0 })),
    customers_by_platform: { TELEGRAM: 2 } };
  const ui = await open('/workspace', { fixture: data }); t.after(ui.close);
  const { d } = ui;
  assert.equal(d.getElementById('growth-customers').textContent, '2', 'do not use legacy experiment-level count');
  assert.equal(d.getElementById('growth-spend').textContent, '$46.20');
  assert.equal(d.getElementById('growth-cac').textContent, '$23.10');
  assert.equal(d.querySelectorAll('.growth-bar').length, 7);
  assert.match(d.querySelector('.growth-bars').getAttribute('aria-label'), /2026-11-27: 2/);
  assert.match(d.getElementById('growth-run-title').textContent, /paused/);
  const telegram = d.querySelector('#growth-channels [data-task-channel="TELEGRAM"]');
  assert.match(telegram.textContent, /Project paused/);
  assert.doesNotMatch(telegram.textContent, /recorded customers/);
  d.querySelector('.ws-nav [data-tab="channels"]').click();
  d.getElementById('workspace-balance-entry').click(); await flush();
  assert.equal(d.querySelector('[data-tab-panel="settings"]').classList.contains('hidden'), false);
  assert.equal(d.getElementById('design-budget').open, true);
  d.querySelector('.ws-nav [data-tab="activity"]').click(); await flush();
  assert.equal(d.getElementById('growth-learning-details').open, false);
  assert.equal(d.getElementById('growth-learning-details').dataset.designGroup, 'progress');
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Home preserves a loaded pause on the first discovery poll and clears it on a project change', async t => {
  let pollProject;
  const ui = await open('/workspace', {beforeScripts(w) {
    const interval = w.setInterval.bind(w);
    w.setInterval = (callback, delay, ...args) => {
      if (delay === 1500) { pollProject = callback; return 0; }
      return interval(callback, delay, ...args);
    };
  }});
  t.after(ui.close);
  const {w,d} = ui;
  assert.match(d.getElementById('growth-run-title').textContent, /paused/);
  pollProject(); await flush(); await flush();
  assert.match(d.getElementById('growth-run-title').textContent, /paused/);
  w.history.replaceState({}, '', '/workspace?project=other');
  pollProject(); await flush(); await flush();
  assert.doesNotMatch(d.getElementById('growth-run-title').textContent, /paused/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('workspace refresh replaces old result measurements rather than leaving the last project totals', async t => {
  const ui = await open('/workspace'); t.after(ui.close);
  const data = structuredClone(fixture);
  data.growth_results = { measurement_state: 'OBSERVED', paid_customers: 3, daily_customers: [], customers_by_platform: {} };
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready', { detail: { data } }));
  assert.equal(ui.d.getElementById('growth-customers').textContent, '3');
  data.growth_results = { measurement_state: 'NO_DATA', paid_customers: null, daily_customers: [] };
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready', { detail: { data } }));
  assert.equal(ui.d.getElementById('growth-customers').textContent, '—');
  assert.equal(ui.d.getElementById('growth-cac').textContent, '—');
  assert.match(ui.d.getElementById('growth-daily').textContent, /No payment data/);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

const activityExample = (state = 'SCHEDULED') => ({
  state, as_of: new Date().toISOString(),
  last_success_at: new Date(Date.now() - 6 * 3600000).toISOString(),
  last_attempt_at: new Date(Date.now() - 6 * 3600000 - 60000).toISOString(),
  last_publication_at: new Date(Date.now() - 8 * 3600000).toISOString(),
  next_at: new Date(Date.now() + 3600000).toISOString(),
  started_at: state === 'SEARCHING' ? new Date(Date.now() - 60000).toISOString() : null,
  attempt_state: state === 'SEARCHING' ? 'SEARCHING' : 'COMPLETED',
  channel_mode: 'AUTO', connection_state: 'CONNECTED', publication_permission: 'ENABLED',
});
const activityWorkspace = () => {
  const data = structuredClone(fixture); data.autopilot.autopilot_status = 'ACTIVE'; return data;
};
const activityChannels = () => [{ ...channels[0], mode: 'AUTO', publisher_mode: 'CLIENT_OWNED',
  publisher_modes: [{ mode: 'CLIENT_OWNED', available: true }], connected: true }];

const manualUrl = '/customer/workspace/project-1/telegram-discovery/requests';
const manualIdle = {state:'IDLE', can_request:true, joins_allowed:true, request_id:null};

test('manual Telegram search queues once, polls only the report and refreshes communities on completion', async t => {
  const activity = activityExample();
  const view = {activity, manual_search:manualIdle, stages:[]};
  let poll, release, retry;
  const ui = await open('/workspace', {query:'?project=project-1', fixture:activityWorkspace(), beforeScripts:w => {
    const timeout = w.setTimeout.bind(w);
    w.setTimeout = (fn, ms, ...args) => {
      if (ms === 600500) { retry = fn; return -2; }
      if (ms !== 10000) return timeout(fn, ms, ...args);
      poll = fn; return -1;
    };
    w.crypto.randomUUID = undefined;
  }, respond:call => {
    if (call.url.endsWith('/telegram-discovery')) return view;
    if (call.url === manualUrl) return new Promise(resolve => { release = resolve; });
  }}); t.after(ui.close);
  const {d,w} = ui;
  d.querySelector('.ws-nav [data-tab="activity"]').click(); await flush();
  const box = d.querySelector('#discovery-activity-status .activity-v5-schedule [data-manual-search]');
  const button = box.querySelector('button');
  const schedule = d.getElementById('discovery-run-title').textContent;
  assert.equal(d.querySelectorAll('[data-request-search]').length, 1);
  assert.equal(button.textContent, 'Start search');
  assert.match(box.textContent, /schedule and limits.*may join/);
  assert.deepEqual(mutations(ui), []);
  button.click(); button.click(); await flush();
  const [post] = mutations(ui);
  assert.equal(mutations(ui).length, 1); assert.equal(post.url, manualUrl);
  assert.equal(post.method, 'POST'); assert.equal(post.credentials, 'same-origin');
  assert.deepEqual(Object.keys(post.body), ['request_id']);
  assert.match(post.body.request_id,/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.ok(button.disabled);
  view.manual_search = {state:'QUEUED', request_id:post.body.request_id, can_request:false, joins_allowed:true};
  release(view.manual_search); await flush();
  assert.match(box.textContent,/Search queued.*within 5 minutes/s);
  const before = ui.calls.length;
  poll(); await flush();
  assert.deepEqual(ui.calls.slice(before).map(c => c.url), [manualUrl.replace('/requests','')]);
  view.manual_search.state = 'RUNNING'; poll(); await flush();
  assert.ok(button.disabled); assert.match(box.textContent,/Checking Telegram communities/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(box.textContent,/Поиск идёт.*Проверяем сообщества/s);
  const now = new Date().toISOString();
  view.latest_search = {completed_at:now, manual:true, access:{checked:3, ready:2, join_required:0, excluded:1}};
  Object.assign(view.manual_search, {state:'COMPLETED', completed_at:now, reason:'COOLDOWN',
    retry_at:new Date(Date.parse(activity.as_of) + 600000).toISOString()});
  const finish = poll; poll = null;
  finish(); await flush(); await flush();
  assert.equal(poll,null);
  assert.equal(ui.calls.slice(before).filter(c => c.url.endsWith('/telegram-communities')).length, 1);
  assert.match(box.textContent,/Запрос выполнен.*Повторить можно после.*МСК/s);
  assert.match(d.querySelector('[data-latest-search-heading]').textContent,/внеплановый/);
  assert.equal(d.querySelector('[data-access-count="ready"]').textContent, '2');
  assert.match(d.querySelector('[data-latest-search-drafts]').textContent,/готовит тексты отдельно/);
  assert.ok(button.disabled);
  retry(); await flush();
  assert.ok(button.disabled);
  Object.assign(view.manual_search, {reason:null, retry_at:null, can_request:true});
  retry(); await flush();
  assert.equal(button.disabled,false); assert.equal(button.textContent,'Запустить поиск');
  picker.value = 'en'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.equal(d.getElementById('discovery-run-title').textContent,schedule);
  assert.equal(mutations(ui).length,1); assert.deepEqual(ui.errors,[]);
});

test('manual Telegram search polls through a failed read and keeps a scheduled result distinct', async t => {
  const data = {activity:activityExample(), stages:[], manual_search:{state:'RUNNING', can_request:false, request_id:'saved'}};
  const fail = {};
  let poll;
  const ui = await open('/workspace', {query:'?project=project-1', fixture:activityWorkspace(), fail, beforeScripts:w => {
    const timeout = w.setTimeout.bind(w);
    w.setTimeout = (fn, ms, ...args) => {
      if (ms !== 10000) return timeout(fn, ms, ...args);
      poll = fn; return -1;
    };
  }, respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined}); t.after(ui.close);
  const box = ui.d.querySelector('[data-manual-search]');
  fail[manualUrl.replace('/requests','')] = 503;
  const read = poll; poll = null; read(); await flush();
  assert.ok(box.hidden); assert.ok(box.querySelector('button').disabled);
  delete fail[manualUrl.replace('/requests','')];
  data.latest_search = {manual:false, completed_at:data.activity.last_success_at};
  data.manual_search = {state:'COMPLETED', completed_at:data.activity.last_success_at, can_request:true};
  const count = ui.calls.filter(c => c.url.endsWith('/telegram-communities')).length;
  poll(); await flush(); await flush();
  assert.equal(box.hidden,false);
  assert.match(box.textContent,/Search request completed/);
  assert.equal(ui.d.querySelector('[data-latest-search-heading]').textContent,'Last completed search');
  assert.equal(ui.calls.filter(c => c.url.endsWith('/telegram-communities')).length,count+1);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('manual Telegram search resumes from saved state, honours blocks and hides on old responses', async t => {
  const data = {activity:activityExample(), stages:[], manual_search:{state:'QUEUED', can_request:false, request_id:'stored'}};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:activityWorkspace(), respond:call =>
    call.url.endsWith('/telegram-discovery') ? data : undefined}); t.after(ui.close);
  const {d,w} = ui, box = d.querySelector('[data-manual-search]'), button = box.querySelector('button');
  assert.match(box.textContent,/Search queued/); assert.ok(button.disabled);
  const reload = async () => {w.dispatchEvent(new w.CustomEvent('partizan:workspace-ready')); await flush();};
  for (const [reason, wording] of [['PAUSED',/Resume Partizan/], ['SETUP_REQUIRED', /Check your Telegram/],
    ['FLOOD_WAIT', /Telegram requested/], ['RETRY', /Waiting for a retry/], ['INACTIVE', /acquisition is off/],
    ['SEARCH_IN_PROGRESS', /already running/]]) {
    data.manual_search = {state:'FAILED',can_request:false,reason}; await reload();
    assert.match(box.textContent,wording); assert.ok(button.disabled); button.click();
  }
  data.manual_search = null; await reload();
  assert.ok(box.hidden); button.click();
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('manual Telegram search retries an ambiguous request with the same ID and re-reads the queue on conflict', async t => {
  const view = {activity:activityExample(), stages:[], manual_search:{...manualIdle,joins_allowed:false}};
  const fail = {[manualUrl]:503};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:activityWorkspace(), fail, respond:call =>
    call.url.endsWith('/telegram-discovery') ? view : undefined}); t.after(ui.close);
  const box = ui.d.querySelector('[data-manual-search]'), button = box.querySelector('button');
  assert.match(box.textContent,/Auto-join is off/);
  button.click(); await flush(); await flush();
  assert.match(box.textContent,/Could not confirm/); assert.equal(button.disabled,false);
  fail[manualUrl] = 409;
  view.manual_search = {state:'RUNNING', request_id:'another-request', can_request:false};
  button.click(); await flush(); await flush();
  const posts = mutations(ui);
  assert.equal(posts.length,2); assert.equal(posts[0].body.request_id,posts[1].body.request_id);
  assert.ok(button.disabled); assert.match(box.textContent,/Searching/);
  assert.doesNotMatch(box.textContent,/confirm|409|503/); assert.deepEqual(ui.errors,[]);
});

test('manual Telegram search ignores late responses across projects and does not post after session loss', async t => {
  const fail = {};
  let finish;
  const ui = await open('/workspace', {query:'?project=project-1', fixture:activityWorkspace(), fail, respond:call => {
    if (call.url.endsWith('/telegram-discovery')) return {activity:activityExample(),stages:[],manual_search:manualIdle};
    if (call.url === manualUrl) return new Promise(resolve => {finish = resolve;});
  }}); t.after(ui.close);
  const {w,d} = ui, box = d.querySelector('[data-manual-search]'), button = box.querySelector('button');
  button.click(); await flush();
  w.history.replaceState({},'', '/workspace?project=other'); w.dispatchEvent(new w.PopStateEvent('popstate'));
  await flush(); await flush();
  finish({state:'QUEUED', request_id:'earlier-project',can_request:false}); await flush();
  assert.equal(button.disabled,false); assert.doesNotMatch(box.textContent,/queued/);
  fail[manualUrl.replace('project-1','other')] = 403;
  button.click(); await flush();
  assert.ok(box.hidden); button.click();
  assert.equal(mutations(ui).length,2); assert.deepEqual(ui.errors,[]);
});

test('Telegram search languages distinguish query intent from saved text evidence in both locales', async t => {
  const activity = activityExample();
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(), respond:call => {
    if (call.url.endsWith('/telegram-discovery')) return {
      activity, last_run_complete:true, stages:[
        {stage:'registry', label:'Saved communities', status:'FAILED_RETRYABLE', candidate_count:13,
         registry_batch:{verified:1, unavailable:1, retry:1}},
        {stage:'native', label:'Telegram search', status:'NO_FIT', search_query:'book club',
          query_language:'en', language_coverage:{ru:3, en:0}, candidate_count:2,
          candidate_handles:['example_one','example_two','joinchat','+private','<script>']},
        {stage:'paid', label:'Web', status:'BLOCKED', candidate_count:0},
      ],
      additional_community_search:{started_at:activity.last_attempt_at, complete:true, stages:[
        {stage:'native', label:'Telegram search', status:'COMPLETED', search_query:'клуб',
         query_language:'ru', candidate_count:1},
      ]},
    };
  }}); t.after(ui.close);
  const {d, w} = ui;
  const labels = d.querySelectorAll('[data-stage-languages]');
  const sourceList = d.querySelector('.tg-discovery-list');
  assert.match(sourceList.textContent,/Selected this pass · 3.*Read · 1.*Unavailable · 1.*Retry · 1.*Saved records · 13/s);
  assert.match(sourceList.textContent,/New public communities found · @example_one, @example_two/);
  assert.doesNotMatch(sourceList.textContent,/joinchat|private|<script>/);
  assert.equal(labels.length, 1);
  assert.match(labels[0].textContent, /Query language · EN.*Saved communities by text language · RU 3 · EN 0/);
  assert.match(labels[0].textContent, /suitable communities checked in the previous 30 minutes/);
  assert.match(d.querySelector('[data-additional-community-search]').textContent, /Query language · RU/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(d.querySelector('[data-stage-languages]').textContent,
    /Язык запроса · EN.*Сохранённые сообщества по языку текста · RU 3 · EN 0.*Право писать проверяется отдельно/);
  assert.match(d.querySelector('[data-additional-community-search]').textContent, /Язык запроса · RU/);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('Telegram link diagnostics explain each pass separately in both locales without exposing addresses', async t => {
  const activity = activityExample();
  const empty = {sources:4,found:0,known:0,added:0,duplicate:0,self_link:0,restricted:0,private:0,bot:0,unsupported:0,deferred:0};
  const registry = stats => ({stage:'registry', label:'Saved communities', status:'COMPLETED',
    candidate_count:18, linked_community_count:stats.added, link_diagnostics:stats});
  const first = registry({sources:6,found:12,known:2,added:3,duplicate:1,self_link:1,restricted:1,private:1,bot:1,
    unsupported:1,deferred:1,raw:'https://t.me/+hiddenToken'});
  const second = registry(empty);
  const result = {completed_at:activity.last_success_at, rounds:[
    {started_at:activity.last_attempt_at, stages:[first]}, {started_at:activity.last_success_at, stages:[second]},
  ]};
  const data = {activity, latest_search:result, last_run_complete:true, last_run_at:activity.last_success_at,
    stages:[second], additional_community_search:{started_at:activity.last_publication_at, stages:[registry({...empty,sources:0})]}};
  const ui = await open('/workspace', {query:'?project=project-1',fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const detail = d.querySelector('.discovery-source-details');
  detail.open = true;
  const scans = () => [...detail.querySelectorAll('[data-link-diagnostics]')].map(row => row.textContent);
  assert.equal(scans().length,3);
  assert.match(scans()[0],/posts, buttons, descriptions and linked channels/);
  assert.match(scans()[0],/Communities scanned · 6.*Telegram links found · 12.*Already in the registry · 2.*saved for verification · 3/);
  assert.match(scans()[0],/Repeated destinations · 1.*Links back to the source · 1.*Restricted communities · 1.*Private links and invites · 1.*Bot links · 1.*unsupported links · 1.*Over the link limit · 1/);
  assert.match(scans()[1],/Communities scanned · 4.*Telegram links found · 0/);
  assert.doesNotMatch(scans()[1],/Over the link limit|invites/);
  assert.match(detail.textContent,/Additional community search · .*MSK.*No suitable communities to scan for links/s);
  assert.doesNotMatch(detail.innerHTML,/hiddenToken|New community links found|Joined and verified/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.equal(detail.open,true);
  assert.match(scans()[0],/постов, кнопок, описаний и связанных каналов/);
  assert.match(scans()[0],/Проверено сообществ · 6.*Найдено ссылок Telegram · 12.*Уже в базе · 2.*добавлено для проверки · 3/);
  assert.match(scans()[0],/Повторные ссылки.*Ссылки на само сообщество.*с ограничениями.*приглашения.*на ботов.*неподдерживаемые ссылки.*Сверх лимита ссылок/);
  assert.match(scans()[1],/Проверено сообществ · 4.*Найдено ссылок Telegram · 0/);
  assert.match(detail.textContent,/Дополнительный поиск сообществ · .*МСК.*Нет подходящих сообществ для поиска по ссылкам/s);
  assert.doesNotMatch(detail.innerHTML,/hiddenToken|Communities scanned|Telegram links found/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('incomplete Telegram link reports never turn into an observed zero or reveal malformed values', async t => {
  const stage = {stage:'registry', label:'Saved communities', status:'COMPLETED', candidate_count:10};
  const invalid = {sources:3,found:1,known:0,added:0,duplicate:0,self_link:0,restricted:0,private:0,bot:0,unsupported:0,deferred:0};
  const data = {activity:activityExample(), stages:[
    {...stage,linked_community_count:2}, {...stage,linked_community_count:0},
    {...stage,link_diagnostics:invalid}, {...stage,link_diagnostics:{...invalid,known:1,bot:'privateToken'}},
    {...stage,link_diagnostics:{sources:3,found:0}}, {...stage,link_diagnostics:{...invalid,known:1},stage:'native'},
  ]};
  const ui = await open('/workspace', {query:'?project=project-1',fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const detail = ui.d.querySelector('.discovery-source-details');
  assert.equal(detail.querySelector('[data-link-diagnostics]'),null);
  assert.match(detail.textContent,/New community links found · 2/);
  assert.doesNotMatch(detail.innerHTML,/privateToken|New community links found · 0|Telegram links found|Already in the registry/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('latest Telegram search separates access checks, source coverage and the current review queue', async t => {
  const data = acquisitionFixture(); data.autopilot.autopilot_status = 'ACTIVE';
  const activity = activityExample();
  const outcome = {
    started_at: activity.last_attempt_at, completed_at: activity.last_success_at,
    access: {checked:5, ready:1, join_required:1, excluded:3, blocked:2, check_failed:1, other:0},
    membership:{attempted:3, joined_and_ready:1, already_ready:0, blocked:2},
    drafts_prepared:null,
  };
  const current = {action_id:'current-draft', platform:'TELEGRAM', action_type:'COMMENT', action_status:'PREPARED',
    opportunity_title:'Current draft', review_queue_eligible:true, review_publish_allowed:true };
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond: call => {
    if (call.url.endsWith('/telegram-discovery')) return {
      activity, latest_search:outcome, last_run_complete:true,
      additional_community_search: {started_at:activity.last_attempt_at, complete:true, stages:[
        {stage:'registry', linked_community_count:2},
        {stage:'native', label:'Telegram search', detail:'Telegram returned no new communities', candidate_count:0},
      ]},
      stages:[{stage:'registry', label:'Saved communities', status:'COMPLETED', candidate_count:10}],
    };
    if (call.url.endsWith('/community-actions')) return [current, {...current, action_id:'previous-draft', saved_from_previous_plan:true}];
  }}); t.after(ui.close);
  const {d} = ui;
  assert.match(d.querySelector('.task-latest-search').textContent, /Last completed search.*5 access checks.*1 confirmed/);
  assert.doesNotMatch(d.querySelector('.task-latest-search').textContent, /10 community records|2 drafts/);
  d.querySelector('#growth-dashboard [data-task-search-details]').click(); await flush();
  const summary = d.querySelector('[data-latest-search-result]');
  assert.match(summary.querySelector('[data-additional-community-search]').textContent,
    /Additional community search.*2 new community references.*Telegram returned no new communities/);
  assert.equal(d.getElementById('design-page-title').textContent, 'Activity');
  assert.match(summary.textContent, /Access checks.*5.*Write access confirmed.*1.*Join needed among checked targets.*1.*Not ready after access check.*3/s);
  assert.match(summary.querySelector('[data-latest-search-drafts]').textContent, /Drafts are prepared separately.*Review queue/);
  assert.match(summary.textContent, /Membership checks during search · 3.*Joined and verified · 1.*Access unconfirmed · 2/);
  assert.equal(d.querySelector('.discovery-source-details').open, false);
  const review = d.querySelector('#discovery-activity-status [data-latest-search-review]');
  assert.match(review.textContent, /1 Telegram draft needs review now/);
  review.querySelector('[data-task-open-review]').click(); await flush();
  assert.equal(d.getElementById('design-page-title').textContent, 'Review queue');
  assert.equal(d.getElementById('workspace-review-queue').querySelectorAll('[data-review-community-action]').length, 1);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('Telegram explains unique target decisions separately from repeated checks and current drafts', async t => {
  const activity = activityExample();
  const result = {
    completed_at:activity.last_success_at, draftable_targets:0, drafts_prepared:null,
    access:{checked:5, ready:3, join_required:0, excluded:2, blocked:0, check_failed:2, other:0},
    target_selection:{total:3, partial:false, targets:[
      {handle:'public_space', mode:'STANDALONE_POST', access:'READY', reason:'SENDER_UNAVAILABLE', duplicates:1},
      {handle:'public_space', mode:'GROUP_REPLY', access:'READY', reason:'PENDING', duplicates:0},
      {handle:null, mode:'CHANNEL_COMMENT', access:'PRECHECK_FAILED', reason:'PRECHECK_FAILED', duplicates:0},
    ]},
  };
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? {activity, stages:[], latest_search:result} : undefined,
  }); t.after(ui.close);
  const {w,d} = ui;
  const summary = d.querySelector('[data-latest-search-result]');
  const detail = summary.querySelector('.activity-v5-search-details');
  const list = detail.querySelector('[data-target-selection]');
  detail.open = true;
  const entries = () => [...list.querySelectorAll('li')].map(item => item.textContent);
  assert.equal(summary.querySelector('[data-access-count="ready"]').textContent,'3');
  assert.match(summary.textContent, /Join needed among checked targets.*0/s);
  assert.match(summary.querySelector('[data-latest-search-targets]').textContent,/eligible for drafting · 0 of 3/);
  assert.equal(entries().length,3);
  assert.match(entries()[0],/@public_space.*Group message.*Write access confirmed.*Duplicate records merged · 1.*No eligible sender/s);
  assert.match(entries()[1],/Target 2 · @public_space.*Group reply.*earlier action here was pending/s);
  assert.match(entries()[2],/Target 3.*Channel comment.*Access check incomplete/s);
  assert.equal(list.querySelector('a,button,input'),null);
  assert.doesNotMatch(d.querySelector('[data-latest-search-review]').textContent,/public_space/);
  assert.match(detail.querySelector('[data-latest-search-drafts]').textContent,/prepared separately/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.equal(detail.open,true);
  assert.match(summary.textContent, /Требуют вступления \(из проверенных\).*0/s);
  assert.match(entries()[0],/@public_space.*Сообщение в группу.*Право писать подтверждено.*нет подходящего отправителя/s);
  assert.match(entries()[1],/Ответ в группе.*незавершённое действие/s);
  assert.match(entries()[2],/Цель 3.*Комментарий к посту.*Проверка доступа не завершена/s);
  assert.doesNotMatch(list.textContent,/Access check|Write access|Group reply|Target 3|PENDING/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('target evidence shows partial coverage, hides raw values and clears on an older search or read failure', async t => {
  const activity = activityExample(), fail = {};
  const result = {
    completed_at:activity.last_success_at, draftable_targets:1, drafts_prepared:null,
    access:{checked:2, ready:1, join_required:1, excluded:0, blocked:0, check_failed:0, other:0},
    target_selection:{total:3, partial:true, targets:[
      {handle:'public_discussion', mode:'CHANNEL_COMMENT', access:'READY', reason:'ELIGIBLE', duplicates:0},
      {handle:'https://t.me/+PRIVATE', mode:'<script>bad()</script>', access:'unknown_code', reason:'__proto__'},
    ]},
  };
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(), fail,
    respond:call => call.url.endsWith('/telegram-discovery') ? {activity, stages:[], latest_search:result} : undefined,
  }); t.after(ui.close);
  const {w,d} = ui;
  const list = d.querySelector('[data-target-selection]');
  assert.match(list.textContent,/Partial list · showing 2 of 3.*@public_discussion.*Eligible for a draft/s);
  assert.match(list.textContent,/Target 2.*Format unknown.*Access unknown.*Decision not recorded/s);
  assert.doesNotMatch(list.textContent,/PRIVATE|unknown_code|__proto__|script/);
  assert.equal(list.querySelector('script'),null);
  const refresh = async () => {
    w.dispatchEvent(new w.CustomEvent('partizan:workspace-ready')); await flush(); await flush();
  };
  const original = result.target_selection;
  delete result.target_selection;
  await refresh();
  assert.match(list.textContent,/Individual target details were not recorded/);
  assert.equal(list.querySelector('li'),null);
  result.target_selection = original;
  await refresh();
  assert.match(list.textContent,/@public_discussion/);
  fail['/customer/workspace/project-1/telegram-discovery'] = 503;
  await refresh();
  assert.equal(list.hidden,true);
  assert.equal(list.textContent,'');
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('a completed search without access details and an empty Telegram queue do not imply zero targets', async t => {
  const data = acquisitionFixture(); data.autopilot.autopilot_status = 'ACTIVE';
  const activity = activityExample();
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond: call => {
    if (call.url.endsWith('/telegram-discovery')) return {
      activity, latest_search:{started_at:activity.last_attempt_at, completed_at:activity.last_success_at, access:null, drafts_prepared:null},
    };
    if (call.url.endsWith('/community-actions')) return [
      {action_id:'reddit-draft', action_status:'PREPARED', platform:'REDDIT', review_queue_eligible:true},
      {action_id:'old-telegram', action_status:'APPROVED', platform:'TELEGRAM', saved_from_previous_plan:true},
    ];
  }}); t.after(ui.close);
  const {d} = ui;
  assert.match(d.querySelector('.task-latest-search').textContent, /Result details not recorded/i);
  assert.doesNotMatch(d.querySelector('.task-latest-search').textContent, /0 targets|no opportunities/i);
  d.querySelector('#growth-dashboard [data-task-search-details]').click(); await flush();
  const summary = d.querySelector('[data-latest-search-result]');
  assert.doesNotMatch(summary.textContent, /No drafts were prepared|0 targets/i);
  const review = d.querySelector('#discovery-activity-status [data-latest-search-review]');
  assert.match(review.textContent, /No Telegram drafts need review right now/);
  assert.equal(review.querySelector('[data-task-open-review]'), null);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

for (const [state, expected] of [
  ['SCHEDULED', /Next search at/], ['SEARCHING', /Searching for new opportunities/],
  ['PAUSED', /Partizan is paused/], ['ACTION_REQUIRED', /Reconnect Telegram/],
  ['DELAYED', /scheduled search is delayed/], ['RETRY_SCHEDULED', /Search will retry/],
]) {
  test(`Home and Progress share factual ${state} status without initiating work`, async t => {
    const value = activityExample(state);
    if (['PAUSED', 'DELAYED'].includes(state)) value.next_at = null;
    const data = activityWorkspace(); if (state === 'PAUSED') data.autopilot.autopilot_status = 'PAUSED';
    const ui = await open('/workspace', { query: '?project=project-1', fixture: data, respond: call =>
      call.url.endsWith('/telegram-discovery') ? { activity: value, stages: [] }
        : call.url.endsWith('/channels') ? activityChannels() : undefined }); t.after(ui.close);
    const home = ui.d.getElementById('growth-run-title');
    assert.match(home.textContent, expected);
    ui.d.querySelector('.ws-nav [data-tab="activity"]').click(); await flush();
    const panel = ui.d.getElementById('telegram-discovery-panel');
    assert.equal(ui.d.getElementById('discovery-run-title').textContent, home.textContent);
    assert.equal(panel.querySelector('.discovery-source-details').open, false);
    assert.match(panel.textContent, /Moscow/);
    assert.equal(mutations(ui).length, 0);
    assert.deepEqual(ui.errors, []);
    const ids = [...ui.d.querySelectorAll('[id]')].map(n => n.id);
    assert.equal(ids.length, new Set(ids).size);
  });
}

test('a passed next search time becomes delayed instead of a future plan, and unknown time stays unknown', async t => {
  let value = activityExample(); value.next_at = new Date(Date.now() - 300000).toISOString();
  const ui = await open('/workspace', { query: '?project=project-1', fixture: activityWorkspace(), respond: call =>
    call.url.endsWith('/telegram-discovery') ? { activity: value, stages: [] }
      : call.url.endsWith('/channels') ? activityChannels() : undefined }); t.after(ui.close);
  const root = ui.d.getElementById('growth-run-title').closest('.telegram-activity-card');
  assert.match(root.textContent, /scheduled search is delayed/);
  assert.equal(root.querySelector('[data-activity-field="next"]').textContent, 'Not confirmed');
  assert.equal(root.querySelector('[data-overdue-row]').hidden, false);
  value = activityExample(); value.next_at = null;
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready')); await flush(); await flush();
  assert.match(root.querySelector('h2').textContent, /time is not available/);
  assert.equal(root.querySelector('[data-activity-field="next"]').textContent, 'Not confirmed');
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('reconnect opens existing Telegram settings without enabling channels or sending anything', async t => {
  const value = activityExample('ACTION_REQUIRED'); value.connection_state = 'NOT_CONNECTED';
  const ui = await open('/workspace', { query: '?project=project-1', fixture: activityWorkspace(), respond: call =>
    call.url.endsWith('/telegram-discovery') ? { activity: value, stages: [] }
      : call.url.endsWith('/channels') ? activityChannels() : undefined }); t.after(ui.close);
  ui.d.querySelector('#growth-dashboard [data-activity-action="CONNECT"]').click(); await flush();
  assert.equal(ui.d.querySelector('[data-tab-panel="channels"]').classList.contains('hidden'), false);
  assert.equal(ui.d.getElementById('design-channel-details').open, true);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('read failure clears old activity dates, and out-of-order refresh cannot restore an older snapshot', async t => {
  const failures = {};
  let olderResolve = null, holdNext = false;
  const ui = await open('/workspace', { query: '?project=project-1', fixture: activityWorkspace(), fail: failures,
    respond: call => {
      if (call.url.endsWith('/channels')) return activityChannels();
      if (!call.url.endsWith('/telegram-discovery')) return;
      if (holdNext) { holdNext = false; return new Promise(resolve => { olderResolve = resolve; }); }
      return { activity: activityExample(), stages: [] };
    } }); t.after(ui.close);
  holdNext = true; ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready')); await flush();
  assert.ok(olderResolve);
  failures['/customer/workspace/project-1/telegram-discovery'] = 503;
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready')); await flush(); await flush();
  const root = ui.d.getElementById('growth-run-title').closest('.telegram-activity-card');
  assert.match(root.querySelector('h2').textContent, /unavailable/);
  assert.equal(root.querySelector('[data-activity-field="last"]').textContent, 'Not available');
  olderResolve({ activity: activityExample('SEARCHING'), stages: [] }); await flush(); await flush();
  assert.match(root.querySelector('h2').textContent, /unavailable/);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('Progress resume uses only the existing explicit status action', async t => {
  const data = activityWorkspace(); data.autopilot.autopilot_status = 'PAUSED';
  const ui = await open('/workspace', { query: '?project=project-1', fixture: data, respond: call => {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/telegram-discovery')) return { activity: activityExample(data.autopilot.autopilot_status === 'PAUSED' ? 'PAUSED' : 'SCHEDULED'), stages: [] };
    if (call.url.endsWith('/autopilot/status')) { data.autopilot.autopilot_status = call.body.status; return {}; }
  } }); t.after(ui.close);
  ui.d.querySelector('.ws-nav [data-tab="activity"]').click(); await flush();
  ui.d.querySelector('#discovery-activity-status [data-activity-action="RESUME"]').click();
  const dialog = ui.d.getElementById('workspace-status-confirmation');
  assert.equal(dialog.open, true);
  assert.equal(mutations(ui).length, 0);
  dialog.querySelector('[type=submit]').click(); await flush(); await flush();
  assert.deepEqual(mutations(ui).map(call => [call.url, call.body]), [
    ['/customer/workspace/project-1/autopilot/status', { status: 'ACTIVE' }],
  ]);
  assert.match(ui.d.getElementById('growth-run-title').textContent, /Next search at/);
  assert.deepEqual(ui.errors, []);
});

test('workspace topology exposes real product sources and history without writes', async t => {
  const ui = await open('/workspace', { query: '?project=project-1', respond: call => {
    if (call.url.endsWith('/product')) return { product: { name: 'Product', description: 'Real saved description' }, history: {
      earliest_saved_input: '<script>literal old input</script>', versions: [
        { revision_id: 'revision-a', confirmed_at: '2026-10-01', facts: { description: 'First saved facts' } },
        { revision_id: 'revision-b', confirmed_at: '2026-11-01', facts: { description: 'Updated saved facts' } },
      ],
    }};
  }}); t.after(ui.close);
  const {d}=ui;
  d.querySelector('[data-workspace-section=activity]').click(); await flush();
  assert.equal(d.getElementById('design-page-title').textContent, 'Activity');
  assert.equal(d.querySelector('.ws-nav [data-tab=activity]').classList.contains('active'), false);
  d.querySelector('[data-workspace-section=strategy]').click(); await flush();
  assert.equal(d.getElementById('design-page-title').textContent, 'Strategy');
  d.getElementById('workspace-project-entry').click(); await flush();
  assert.equal(d.querySelector('[data-tab-panel=settings]').classList.contains('workspace-project-mode'), true);
  const tabs=d.querySelectorAll('.project-evidence-nav button');
  tabs[1].click();
  assert.match(d.querySelector('.project-evidence-sources').textContent, /literal old input/);
  assert.equal(d.querySelector('.project-evidence-sources script'), null);
  tabs[2].click();
  assert.equal(d.querySelectorAll('.project-evidence-history details').length, 2);
  assert.match(d.querySelector('.project-evidence-history').textContent, /Before: First saved facts/);
  assert.equal(mutations(ui).length, 0); assert.deepEqual(ui.errors, []);
});

test('global pause notice resumes through the native status action from Channels', async t => {
  const data = activityWorkspace(); data.autopilot.autopilot_status = 'PAUSED';
  const ui = await open('/workspace', { query: '?project=project-1', fixture: data, respond: call => {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/autopilot/status')) { data.autopilot.autopilot_status = call.body.status; return {}; }
  }}); t.after(ui.close);
  ui.d.querySelector('.ws-nav [data-tab=channels]').click(); await flush();
  assert.equal(ui.d.querySelector('.workspace-global-pause').hidden, false);
  ui.d.querySelector('.workspace-global-pause button').click();
  const dialog = ui.d.getElementById('workspace-status-confirmation');
  assert.match(dialog.textContent, /Resume this project/);
  assert.equal(mutations(ui).length, 0);
  dialog.querySelector('[type=submit]').click(); await flush(); await flush();
  assert.deepEqual(mutations(ui).map(call => [call.url, call.body]), [
    ['/customer/workspace/project-1/autopilot/status', { status: 'ACTIVE' }],
  ]);
  assert.deepEqual(ui.errors, []);
});

test('project pause can be canceled and sends only the confirmed request', async t => {
  const data = activityWorkspace(); data.autopilot.autopilot_status = 'ACTIVE';
  let complete;
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond:call => {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/autopilot/status')) return new Promise(resolve => {
      complete = () => { data.autopilot.autopilot_status = call.body.status; resolve({}); };
    });
  }}); t.after(ui.close);
  const pause = ui.d.getElementById('pause-button');
  const dialog = ui.d.getElementById('workspace-status-confirmation');
  const cancel = dialog.querySelector('[data-status-cancel]');
  const confirm = dialog.querySelector('[type=submit]');
  pause.click();
  assert.match(dialog.textContent, /stop automatic work/);
  assert.equal(ui.d.activeElement, cancel);
  assert.deepEqual(mutations(ui), []);
  cancel.click();
  assert.equal(dialog.open, false);
  assert.equal(ui.d.activeElement, pause);
  assert.deepEqual(mutations(ui), []);
  pause.click();
  confirm.click();
  confirm.click();
  await flush();
  assert.equal(confirm.disabled, true);
  assert.equal(cancel.disabled, true);
  assert.deepEqual(mutations(ui).map(call => [call.url, call.body]), [
    ['/customer/workspace/project-1/autopilot/status', {status:'PAUSED'}],
  ]);
  assert.equal(typeof complete, 'function');
  complete();
  await flush(); await flush();
  assert.equal(dialog.open, false);
  assert.equal(data.autopilot.autopilot_status, 'PAUSED');
  assert.deepEqual(ui.errors, []);
});

function acquisitionFixture(kind = 'WORK') {
  const data = performanceFixture();
  data.autopilot.growth_balance = {...balance, used_usd:38.4, available_usd:61.6, reserved_usd:0};
  for (const p of Object.values(data.performance.periods)) {
    const count = kind === 'WORK' ? 12 : kind === 'VISIT' ? 24 : 3;
    p.unassigned_spend_usd=0; p.channels[0].spent_usd=p.spent_usd;
    p.acquisition={kind, label:kind==='WORK'?'Confirmed publications':kind==='VISIT'?'Recorded visit events':'Attributed first bot starts',
      count, publication_count:12, community_count:1, cost_per_result_usd:kind==='WORK'?null:p.spent_usd/count,
      measured_platforms:kind==='WORK'?[]:['TELEGRAM'], channel_counts:{TELEGRAM:count},
      daily:p.daily.map((row,i)=>({day:row.day,count:i===p.daily.length-1?count:0})),
      definition:kind==='WORK'?'Confirmed work is not a measure of acquired customers.':'Recorded attributed events.',
      coverage_note:'Unknown measurement is not zero. Attribution does not establish incremental impact.'};
    p.publications[0].preparation_basis={prepared_at:'2026-11-25T12:00:00Z',product_revision_id:'old-revision',
      product_facts:{name:'Frozen product',description:'Exact old source <script>bad()</script>'},
      placement_reason:'Specific saved audience match',approach:{hypothesis:'Original approach',execution_steps:['Respond to context'],tactic:'CONVERSATION',success_metric:'Recorded interest'}};
  }
  data.performance.spending_history_reconciled=true;
  data.performance.spending_records=[{kind:'SPEND',occurred_at:'2026-11-26T12:00:00Z',platform:'TELEGRAM',amount_usd:38.4,description:'Saved dated cost'}];
  return data;
}

test('late first-launch adapter restores completed discovery and action reads for the selected project', async t => {
  const data = acquisitionFixture();
  data.autopilot = {...data.autopilot, autopilot_status:'RESEARCHING', paid_customers:0,
    growth_balance:{...data.autopilot.growth_balance, funded_usd:0, available_usd:0, used_usd:0, reserved_usd:0}};
  data.performance.all_time_spent_usd = 0;
  for (const p of Object.values(data.performance.periods)) {
    p.publication_count = 0; p.publications = []; p.acquisition.count = 0;
  }
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, deferFirstLaunch:true,
    respond(call) {
      if (call.url.endsWith('/telegram-discovery')) return {status:'NOT_RUN', activity:{state:'RESEARCH_ONLY'}};
      if (call.url.endsWith('/channels')) return channels.map(c => ({...c, experiment_count:0}));
    }});
  t.after(ui.close);
  assert.ok(ui.calls.some(c => c.url.endsWith('/community-actions')));
  ui.w.eval(fs.readFileSync(path.join(root, 'app/web/workspace.first-launch.v4.js'), 'utf8'));
  const panel = ui.d.getElementById('workspace-first-launch');
  assert.equal(panel.hidden, false);
  assert.match(panel.textContent, /Where to start/);
  assert.equal(mutations(ui).length, 0);
});

test('Overview uses the period’s exact publication receipt and falls back to the saved record', async t => {
  const data = acquisitionFixture();
  const recent = data.performance.periods['7'].publications[0];
  recent.target_url = 'https://t.me/community/42';
  recent.published_url = 'https://t.me/community/42?comment=7';
  const other = data.performance.periods['30'].publications[0];
  other.title = 'Separate retained record';
  other.published_url = 'javascript:alert(1)';
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data});
  t.after(ui.close);
  const {d, w} = ui, receipt = d.getElementById('workspace-outcome-receipt');
  assert.equal(receipt.querySelector('a').href, recent.published_url);
  assert.equal(receipt.querySelector('strong').textContent, recent.title);
  assert.equal(receipt.querySelector('script'), null);
  const select = d.getElementById('growth-period-select');
  select.value = '30';
  select.dispatchEvent(new w.Event('change', {bubbles:true}));
  await flush();
  assert.equal(receipt.querySelector('a'), null);
  receipt.querySelector('button').click();
  await flush();
  assert.equal(d.getElementById('workspace-evidence-title').textContent, other.title);
  d.querySelector('[data-v3-close]').click();
  await flush();
  d.querySelector('[data-outcome-tracking]').click();
  await flush();
  assert.equal(d.getElementById('results-connection').open, true);
  assert.equal(d.getElementById('results-period').value, '30');
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('Results stays complete through a delayed or failed refresh of the open project', async t => {
  const data = acquisitionFixture();
  data.project.name = 'Saved project name';
  data.llm_costs_available = true;
  const workspaceUrl = '/customer/workspace/project-1';
  const fail = {};
  let finish, delayNext = false;
  const ui = await open('/workspace', { fixture: data, fail, respond(call) {
    if (call.url === llmCostUrl) return llmCostReport();
    if (call.url === workspaceUrl && delayNext) {
      delayNext = false;
      return new Promise(resolve => { finish = resolve; });
    }
  } });
  t.after(ui.close);
  openResults(ui);
  await flush();
  const chart = ui.d.getElementById('results-chart-bars');
  const total = ui.d.getElementById('results-chart-total');
  const status = ui.d.getElementById('results-refresh-status');
  const costs = ui.d.getElementById('results-llm-costs');
  costs.open = true;
  const refresh = () => ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:community-action-updated', {
    detail: { projectId: 'project-1' },
  }));
  const before = chart.innerHTML;
  assert.equal(chart.hidden, false);
  assert.equal(total.textContent, '12 confirmed publications');
  assert.equal(costs.hidden, false);
  assert.match(costs.textContent, /0\.12359 \(partial\)/);
  delayNext = true;
  refresh();
  await flush();
  assert.equal(chart.hidden, false);
  assert.equal(chart.innerHTML, before);
  assert.equal(total.textContent, '12 confirmed publications');
  assert.equal(status.hidden, true);
  assert.equal(costs.open, true);
  assert.equal(ui.d.getElementById('design-project-name').textContent, 'Saved project name');
  const next = structuredClone(data);
  next.performance.periods['7'].acquisition.count = 13;
  finish(next);
  await flush(); await flush();
  assert.equal(total.textContent, '13 confirmed publications');
  assert.equal(ui.calls.filter(call => call.url === llmCostUrl).length, 1);
  fail[workspaceUrl] = 503;
  refresh();
  await flush();
  assert.equal(total.textContent, '13 confirmed publications');
  assert.equal(chart.hidden, false);
  assert.match(status.textContent, /last loaded results/);
  assert.equal(status.hidden, false);

  fail[workspaceUrl] = 403;
  refresh();
  await flush();
  assert.equal(chart.hidden, true);
  assert.equal(ui.d.getElementById('results-acquisition-summary'), null);
  assert.equal(costs.hidden, true);
  assert.equal(ui.d.getElementById('results-llm-costs-content').textContent, '');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('a bot correction discards late research and only offers resume after fresh research', async t => {
  const data = structuredClone(fixture);
  Object.assign(data.project, { launch_unlocked: true, research_state: 'READY' });
  data.autopilot.setup_complete = false;
  const workspaceUrl = '/customer/workspace/project-1';
  const report = title => ({ state:'READY', icps:[{ title, score:1, description:title }], opportunities:[] });
  let restore;
  const ui = await open('/workspace', { query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/telegram-discovery')) return { activity:activityExample('PAUSED') };
    if (call.url.endsWith('/deep-research')) {
      if (!restore) return new Promise(resolve => { restore = resolve; });
      data.project.research_state = 'READY';
      return report('Bot audience');
    }
  }}); t.after(ui.close);
  const field = id => ui.d.getElementById(id);
  const updated = projectId => ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:telegram-bot-updated', { detail:{projectId} }));
  assert.equal(field('resume-button').classList.contains('hidden'), false);
  updated('other-project'); await flush();
  assert.equal(ui.calls.filter(call => call.url === workspaceUrl).length, 1);
  data.project.research_state = 'NOT_STARTED';
  updated('project-1'); await flush();
  restore(report('Old channel audience')); await flush();
  assert.equal(field('research-results').textContent, '');
  assert.equal(field('resume-button').classList.contains('hidden'), true);
  assert.equal(ui.d.querySelector('[data-activity-action="RESUME"]'), null);
  assert.equal(mutations(ui).length, 1, 'only the original saved report was requested');
  field('research-button').click(); await flush(); await flush();
  assert.match(field('research-results').textContent, /Bot audience/);
  assert.equal(field('resume-button').classList.contains('hidden'), false);
  assert.equal(field('paused-research-button').classList.contains('hidden'), true);
  assert.ok(mutations(ui).every(call => call.url.endsWith('/deep-research')));
  assert.deepEqual(ui.errors, []);
});

test('restoring saved research on startup does not reread the workspace or empty Results', async t => {
  const data = acquisitionFixture();
  Object.assign(data.project, { launch_unlocked: true, research_state: 'READY' });
  const workspaceUrl = '/customer/workspace/project-1';
  const ui = await open('/workspace', { query: '?project=project-1#/results?period=7', fixture: data,
    respond: call => call.url === `${workspaceUrl}/deep-research`
      ? { state: 'READY', icps: [{ title: 'Saved segment', score: 1, description: 'Saved research' }], opportunities: [] }
      : undefined,
  });
  t.after(ui.close);
  await flush(); await flush();
  assert.match(ui.d.getElementById('research-results').textContent, /Saved segment/);
  assert.equal(ui.calls.filter(call => call.url === workspaceUrl).length, 1);
  assert.equal(ui.d.getElementById('results-chart-total').textContent, '12 confirmed publications');
  assert.equal(ui.d.getElementById('results-chart-bars').hidden, false);
  assert.deepEqual(ui.errors, []);
});

test('v3 falls back to confirmed work and shares the selected period with Results without writes', async t => {
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture()});t.after(ui.close);
  assert.equal(ui.d.getElementById('growth-customers').textContent,'12');
  assert.equal(ui.d.getElementById('growth-customers').previousElementSibling.textContent,'Confirmed publications');
  assert.equal(ui.d.getElementById('growth-cac').textContent,'1');
  assert.equal(ui.d.getElementById('growth-spend').textContent,'$25.60');
  const period=ui.d.getElementById('growth-period-select');period.value='30';period.dispatchEvent(new ui.w.Event('change',{bubbles:true}));await flush();
  assert.equal(ui.d.getElementById('results-period').value,'30');
  assert.equal(ui.d.getElementById('growth-spend').textContent,'$38.40');
  assert.match(ui.d.getElementById('growth-tracking-note').textContent,/not a measure of acquired customers/);
  const brief=ui.d.getElementById('workspace-project-entry');
  assert.equal(brief.parentElement.id,'workspace-navigation');
  const status=ui.d.getElementById('growth-run-title').closest('.telegram-activity-card');
  assert.equal(status.querySelector('.telegram-activity-times').parentElement.tagName,'DETAILS');
  assert.equal(status.querySelector('.telegram-activity-details').open,false);
  const previousRouteCount=ui.w.history.length;
  ui.d.getElementById('project-menu').open=true;brief.click();await flush();
  assert.equal(ui.d.getElementById('project-menu').open,false);
  assert.equal(ui.w.history.length,previousRouteCount+1);
  assert.equal(ui.d.querySelector('[data-tab-panel="settings"]').classList.contains('workspace-project-mode'),true);
  ui.d.querySelector('.ws-nav [data-tab=overview]').click();await flush();
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

for(const [kind,label,count] of [['VISIT','Recorded visit events','24'],['BOT_START','Attributed first bot starts','3']]) {
  test(`v3 reports ${kind} as its own measure rather than customers`,async t=>{
    const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(kind)});t.after(ui.close);
    assert.equal(ui.d.getElementById('growth-customers').previousElementSibling.textContent,label);
    assert.equal(ui.d.getElementById('growth-customers').textContent,count);
    ui.d.querySelector('.ws-nav [data-tab=activity]').click();await flush();
    assert.match(ui.d.getElementById('results-chart-total').textContent,new RegExp(count));
    assert.equal(ui.d.querySelectorAll('#results-chart-bars .results-chart-day').length,7);
    const firstDay=ui.d.querySelector('#results-chart-bars [role=radio]');
    firstDay.click();
    assert.equal(firstDay.getAttribute('aria-checked'),'true');
    assert.match(ui.d.getElementById('results-day-readout').textContent,/· 0/);
    assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
  });
}

test('Results groups its period, selects a publication day and keeps the dates in UTC', async t => {
  const data = acquisitionFixture();
  for (const period of Object.values(data.performance.periods)) {
    period.publications[0].published_at = '2026-11-27T00:49:00+03:00';
  }
  const ui = await open('/workspace', { fixture: data }); t.after(ui.close);
  openResults(ui); await flush();
  const {d,w} = ui;
  assert.equal(d.getElementById('results-chart-title').textContent, 'Publications over time');
  const period = d.getElementById('results-period');
  assert.equal(period.closest('.results-period-group'), d.getElementById('results-period-dates').closest('.results-period-group'));
  const chart = d.getElementById('results-chart-bars');
  assert.equal(chart.getAttribute('role'), 'radiogroup');
  assert.equal(d.querySelector('#results-performance input[type=range]'), null);
  const readout = d.getElementById('results-day-readout');
  const selected = () => chart.querySelector('[role=radio][aria-checked=true]');
  assert.equal(selected().dataset.resultsDay,'2026-11-27');
  const day = chart.querySelector('[data-results-day="2026-11-25"]');
  day.click();
  assert.equal(selected(), day);
  assert.match(readout.textContent, /25 Nov · 0 publications/);
  day.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
  assert.equal(selected().dataset.resultsDay, '2026-11-26');
  assert.equal(d.activeElement, selected());
  period.value = '30';
  period.dispatchEvent(new w.Event('change', {bubbles:true}));
  assert.equal(chart.querySelectorAll('[role=radio]').length, 30);
  assert.equal(selected().dataset.resultsDay, '2026-11-26');
  assert.equal(d.getElementById('growth-period-select').value, '30');
  const receipt = d.querySelector('#results-publication-rows [data-v3-publication="published-0"]');
  assert.match(receipt.closest('tr').textContent, /26 Nov 2026.*21:49 UTC/);
  receipt.click(); await flush();
  assert.match(d.getElementById('workspace-evidence-dialog').textContent, /26 Nov 2026.*21:49 UTC/);
  d.querySelector('[data-v3-close]').click();
  d.getElementById('results-chart-spend').click(); await flush();
  assert.equal(d.getElementById('results-chart-title').textContent, 'Spend over time');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('Overview opens the publication chart independently of customer attribution and steps through UTC days', async t => {
  const data = acquisitionFixture('VISIT');
  for (const p of Object.values(data.performance.periods)) {
    p.daily.forEach(row => { row.confirmed_publications = row.day === '2026-11-25' ? 12 : 0; });
  }
  const ui = await open('/workspace', {fixture:data}); t.after(ui.close);
  const {d, w} = ui;
  const period = d.getElementById('growth-period-select');
  period.value = '30'; period.dispatchEvent(new w.Event('change', {bubbles:true}));
  const trend = d.querySelector('[data-v3-publications-trend]');
  assert.equal(trend.hidden, false);
  assert.equal(d.querySelector('.workspace-mini-bars'), null);
  assert.equal(d.querySelector('#growth-daily input').max, '29');
  trend.click(); await flush();
  assert.equal(w.location.hash, '#/results?period=30');
  assert.equal(d.getElementById('results-chart-publications').getAttribute('aria-pressed'),'true');
  const readout = d.getElementById('results-day-readout');
  assert.match(readout.textContent, /25 Nov · 12 publications · \$0.00 spent/);
  d.getElementById('results-day-next').click();
  assert.match(readout.textContent, /26 Nov · 0 publications/);
  d.getElementById('results-day-next').click();
  assert.equal(d.getElementById('results-day-next').disabled,true);
  d.getElementById('results-chart-spend').click();
  assert.match(readout.textContent,/27 Nov · \$38.40 · 0 publications/);
  d.getElementById('results-chart-customers').click();
  assert.match(readout.textContent,/27 Nov · 24 visit events/);
  const language = d.getElementById('partizan-ui-language');
  language.value = 'ru'; language.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.equal(d.getElementById('results-chart-title').textContent,'Переходы по дням');
  assert.match(readout.textContent,/24 перехода · 0 публикаций/);
  assert.equal(d.getElementById('results-day-previous').getAttribute('aria-label'),'Предыдущий день');
  language.value = 'en'; language.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(readout.textContent,/27 Nov · 24 visit events/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('v3 publication uses its preserved basis, escapes sources and clears on project change',async t=>{
  const data=acquisitionFixture();const ui=await open('/workspace',{query:'?project=project-1',fixture:data});t.after(ui.close);
  ui.d.querySelector('.ws-nav [data-tab=activity]').click();await flush();
  ui.d.querySelector('[data-v3-publication="published-0"]').click();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');assert.equal(modal.open,true);
  assert.match(modal.textContent,/Frozen product/);assert.match(modal.textContent,/Original approach/);
  assert.equal(modal.querySelector('script'),null);assert.equal(modal.querySelector('a[href^="javascript:"]'),null);
  data.project.name='Todays new product';ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-ready',{detail:{projectId:'project-1',data}}));await flush();
  assert.match(modal.textContent,/Frozen product/);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading',{detail:{projectId:'other'}}));
  assert.equal(modal.open,false);assert.equal(modal.textContent,'');
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 never substitutes todays product for a missing preparation snapshot',async t=>{
  const data=acquisitionFixture();delete data.performance.periods['7'].publications[0].preparation_basis;
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data});t.after(ui.close);
  ui.d.querySelector('.ws-nav [data-tab=activity]').click();await flush();ui.d.querySelector('[data-v3-publication="published-0"]').click();await flush();
  assert.match(ui.d.getElementById('workspace-evidence-dialog').textContent,/Today’s product or strategy is not substituted/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 balance is read only, shows reservations separately and exposes native funding only on request',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture()});t.after(ui.close);
  ui.d.getElementById('growth-balance-details').click();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');assert.equal(modal.open,true);
  assert.equal(ui.d.querySelector('[data-tab-panel="overview"]').classList.contains('hidden'),false);
  assert.match(modal.textContent,/Saved dated cost/);assert.match(modal.textContent,/Reserved · not spent/);
  assert.equal(mutations(ui).length,0);
  modal.querySelector('[data-v3-fund]').click();await flush();
  assert.equal(modal.open,false);assert.equal(ui.d.getElementById('design-budget').open,true);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('wallet funding and ongoing paid advertising require distinct intentional actions', async t => {
  const data = acquisitionFixture();
  data.autonomous_spend_confirmed = false;
  data.target_max_cac = null;
  const ui = await open('/workspace', {fixture: data, respond: call => {
    if (call.method === 'PUT' && call.url === '/customer/workspace/project-1/autopilot') {
      data.autonomous_spend_confirmed = call.body.confirm_autonomous_spend;
      data.target_max_cac = call.body.target_max_cac;
      return {};
    }
  }});
  t.after(ui.close);
  const {d, w} = ui;
  const wallet = d.getElementById('workspace-evidence-dialog');
  const target = d.getElementById('max-cac');
  const confirmation = d.getElementById('spend-confirm');
  const form = d.getElementById('guardrail-form');
  assert.equal(d.getElementById('fund-amount').value, '');
  assert.equal(target.value, '');
  d.getElementById('growth-balance-details').click(); await flush();
  assert.match(wallet.textContent, /Automatic advertising needs separate permission/);
  wallet.querySelector('[data-v3-permission]').click(); await flush();
  assert.equal(form.closest('details').open, true);
  assert.equal(d.activeElement, target);
  confirmation.checked = true;
  target.value = '15.25';
  target.dispatchEvent(new w.Event('input', {bubbles:true}));
  assert.equal(confirmation.checked, false);
  assert.equal(form.checkValidity(), false);
  assert.deepEqual(mutations(ui), []);
  confirmation.checked = true;
  form.requestSubmit(form.querySelector('[type=submit]')); await flush(); await flush();
  assert.deepEqual(mutations(ui).map(c => [c.method, c.url, c.body]), [
    ['PUT', '/customer/workspace/project-1/autopilot', {target_max_cac:15.25, confirm_autonomous_spend:true}],
  ]);
  assert.equal(confirmation.checked, false);
  assert.equal(d.getElementById('paid-permission-state').textContent, 'Permission granted');
  d.getElementById('workspace-balance-entry').click(); await flush();
  assert.match(wallet.textContent, /saved paid-test permission covers this deposit/);
  assert.match(wallet.textContent, /\$15\.25/);
  wallet.querySelector('[data-v3-fund]').click(); await flush();
  assert.equal(d.getElementById('fund-amount').value, '');
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('v3 primary Telegram toggle means AUTO and advanced research remains separate',async t=>{
  const rows=manageChannels();rows[0].capabilities=[{capability:'PUBLISH',ready:true}];rows[0].mode='OFF';
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:manageRespond(rows,call=>{
    if(call.method==='PUT'&&call.url.endsWith('/channels')){rows[0].mode=call.body.channels[0].mode;return rows;}
  })});t.after(ui.close);await enterTelegram(ui);
  assert.equal(ui.d.querySelector('.channel-manage-advanced').open,false);
  const toggle=ui.d.querySelector('.channel-manage-promotion .channel-toggle');assert.ok(toggle);toggle.checked=true;
  toggle.dispatchEvent(new ui.w.Event('change',{bubbles:true}));await flush();await flush();
  assert.deepEqual(mutations(ui).map(c=>[c.url,c.body]),[['/customer/workspace/project-1/channels',{channels:[{platform:'TELEGRAM',mode:'AUTO'}]}]]);
  assert.deepEqual(ui.errors,[]);
});

test('v3 profile and story assets are read from saved scoped records without applying or publishing',async t=>{
  const rows=manageChannels();
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:manageRespond(rows,call=>{
    if(call.url.endsWith('/telegram/profile-packs'))return [{id:'pack-1',project_id:'project-1',name:'Saved persona',display_name:'A saved <script>name</script>',bio:'Saved bio',cta_value:'https://example.test',status:'APPLIED'}];
    if(call.url.endsWith('/story-publications'))return [{id:'story-1',pack_id:'pack-1',project_id:'project-1',caption:'Saved draft story',status:'DRAFT',created_at:'2026-11-26T12:00:00Z'}];
  })});t.after(ui.close);await enterTelegram(ui);
  ui.d.querySelector('[data-v3-profile]').click();await flush();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');assert.equal(modal.open,true);
  assert.match(modal.textContent,/Saved bio/);assert.match(modal.textContent,/Saved draft story/);
  assert.match(modal.textContent,/DRAFT/);assert.equal(modal.querySelector('script'),null);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 failed asset reads are not described as an empty profile',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:manageRespond(manageChannels()),fail:{'/customer/workspace/project-1/telegram/profile-packs':503}});t.after(ui.close);await enterTelegram(ui);
  ui.d.querySelector('[data-v3-profile]').click();await flush();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');assert.match(modal.textContent,/could not be read/);
  assert.doesNotMatch(modal.textContent,/No saved profile pack/);assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 current activity survives the real nested native click and deep link',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture()});t.after(ui.close);
  ui.d.querySelector('[data-workspace-section=activity]').click();await flush();
  ui.d.querySelector('[data-design-result=progress]').click();await flush();await flush();
  assert.match(ui.w.location.hash,/^#\/activity\/progress\?/);
  assert.equal(ui.d.getElementById('design-page-title').textContent,'Activity');
  assert.equal(ui.d.getElementById('current-work').hasAttribute('data-design-hidden'),false);
  ui.d.querySelector('[data-design-result=history]').click();await flush();
  assert.match(ui.w.location.hash,/^#\/activity\/history\?/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 close exits a chain of publication, channel and balance details in one click',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture()});t.after(ui.close);
  ui.d.querySelector('.ws-nav [data-tab=activity]').click();await flush();
  ui.d.querySelector('[data-v3-publication="published-0"]').click();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');
  modal.querySelector('[data-v3-channel]').click();await flush();modal.querySelector('[data-v3-balance]').click();await flush();
  assert.ok(modal.querySelector('[data-v3-back]'));
  modal.querySelector('[data-v3-close]').click();await flush();
  assert.equal(modal.open,false);assert.match(ui.w.location.hash,/^#\/results\?/);
  assert.equal(ui.d.getElementById('design-page-title').textContent,'Results');
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 strategy uses retained product and voice, folds diagnostics and does not count channels as audience hypotheses',async t=>{
  const data=acquisitionFixture();data.preview_directions=[{name:'Telegram'},{name:'Reddit'},{name:'Meta'},{name:'TikTok'}];
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,respond(call){
    if(call.url.endsWith('/product'))return {product:{...productCard,status:'CONFIRMED',customer_hypotheses:['Audience <script>bad()</script>']},voice:{versions:[{status:'ASSIGNED_VOICE',source_matches_current_product:true,character:{character_summary:'A specific saved voice',default_tone:'Concise and playful'}}]},history:{versions:[]}};
  }});t.after(ui.close);
  ui.d.querySelector('[data-workspace-section=strategy]').click();await flush();
  const summary=ui.d.getElementById('workspace-strategy-summary');
  assert.equal(summary.hasAttribute('data-design-hidden'),false);
  assert.match(summary.textContent,/A specific saved voice/);
  assert.match(summary.textContent,/Audience <script>bad\(\)<\/script>/);
  assert.equal(summary.querySelector('script'),null);
  assert.equal(ui.d.getElementById('workspace-v3-learning'), null, 'Strategy stays out of Overview');
  assert.equal(ui.d.querySelector('.research-card').closest('.v3-strategy-archive').open,false);
  ui.d.getElementById('autoresearch-tab').click();await flush();assert.match(ui.w.location.hash,/strategy\/tests/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 product separates a pending clarification from legacy facts and opens it without a new analysis',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond(call){
    if(call.url.endsWith('/product'))return {product:{...productCard,name:'Promoted asset: legacy',description:'Promoted asset: legacy Asset type: channel Market: any',value_proposition:'Promoted asset: legacy'},pending:productDraft,history:{versions:[]},voice:{versions:[]}};
  }});t.after(ui.close);
  const summary=ui.d.getElementById('product-card-summary');
  assert.doesNotMatch(summary.textContent,/Promoted asset:/);assert.match(summary.textContent,/needs review/);
  assert.equal(ui.d.getElementById('product-rescan-form').classList.contains('hidden'),true);
  ui.d.getElementById('product-rescan-start').click();await flush();
  assert.equal(ui.d.getElementById('product-rescan-form').classList.contains('hidden'),false);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 late adapters replay an already loaded workspace without reloading it',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),lateAdapters:true});t.after(ui.close);
  assert.equal(ui.d.getElementById('growth-customers').textContent,'12');
  assert.equal(ui.d.getElementById('growth-customers').previousElementSibling.textContent,'Confirmed publications');
  ui.d.querySelector('[data-workspace-section=strategy]').click();await flush();
  assert.equal(ui.d.getElementById('workspace-strategy-summary').hasAttribute('data-design-hidden'),false);
  const reads=ui.calls.filter(c=>c.url==='/customer/workspace/project-1').length;
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-snapshot-request'));await flush();
  assert.equal(ui.calls.filter(c=>c.url==='/customer/workspace/project-1').length,reads);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 folds every undated record including failed delivery with an unrelated execution timestamp',async t=>{
  const actions=[
    {action_id:'published',platform:'TELEGRAM',action_type:'COMMENT',action_status:'EXECUTED',execution_at:'2026-11-26T12:00:00Z',content_text:'Published'},
    {action_id:'undated',platform:'TELEGRAM',action_type:'COMMENT',action_status:'PREPARED',prepared_at:'invalid',content_text:'Saved draft'},
    {action_id:'failed',platform:'TELEGRAM',action_type:'COMMENT',action_status:'FAILED',execution_at:'2026-09-23T12:00:00Z',content_text:'Old failed attempt'},
  ];
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:c=>c.url.endsWith('/community-actions')?actions:undefined});t.after(ui.close);
  ui.d.querySelector('[data-workspace-section=activity]').click();await flush();
  const archive=ui.d.querySelector('.v3-undated-archive');assert.ok(archive);assert.equal(archive.open,false);
  assert.equal(archive.querySelectorAll('.community-action-card').length,2);
  const status=ui.d.querySelector('[data-history-filter=status]');
  assert.equal(status.value,'EXECUTED');
  assert.equal(ui.d.querySelector('[data-history-filter=days]').value,'7');
  status.value='ALL';status.dispatchEvent(new ui.w.Event('change',{bubbles:true}));
  const period=ui.d.querySelector('[data-history-filter=days]');period.value='UNKNOWN';period.dispatchEvent(new ui.w.Event('change',{bubbles:true}));
  assert.equal(archive.open,true);assert.equal(ui.d.querySelector('[data-action-id=failed]').hidden,false);
  period.value='7';period.dispatchEvent(new ui.w.Event('change',{bubbles:true}));
  assert.equal(archive.closest('.community-action-day').hidden,true);
  assert.equal(ui.d.querySelector('[data-action-id=published]').hidden,false);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

for (const attemptState of ['COMPLETED', 'FAILED']) test(`v3 separates a blocked publishing check from a ${attemptState} search and folds saved work`,async t=>{
  const value=activityExample('SCHEDULED');value.execution={state:'BLOCKED',reason_code:'CONCURRENT_EXECUTION_LIMIT',recorded_at:value.last_attempt_at,message:'Automatic publication is waiting: the limit for simultaneous executions is reached.'};
  value.attempt_state=attemptState;
  const data=acquisitionFixture();data.autopilot.autopilot_status='ACTIVE';
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,respond:c=>c.url.endsWith('/telegram-discovery')?{activity:value,stages:[]}:undefined});t.after(ui.close);
  assert.match(ui.d.querySelector('#growth-dashboard .telegram-activity-outcome').textContent,/Publishing check.*limit for simultaneous/s);
  assert.match(ui.d.getElementById('growth-run-title').textContent,/Next search/);
  ui.d.querySelector('[data-workspace-section=activity]').click();await flush();ui.d.querySelector('[data-design-result=progress]').click();await flush();
  assert.match(ui.d.querySelector('#discovery-activity-status .telegram-activity-outcome').textContent,/Publishing check.*limit for simultaneous/s);
  assert.equal(ui.d.getElementById('work-state').textContent,'Saved');
  assert.equal(ui.d.querySelector('.current-card').closest('.v3-progress-archive').open,false);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 Strategy retains learning decisions without presenting operational failures as strategy',async t=>{
  const data=acquisitionFixture();data.autopilot.recent_decisions=[
    {kind:'GROWTH_CONTROL',outcome:'FAILED',decision:'UNKNOWN',reasons:['Growth Manager evaluation failed: UUID(PRIVATE)']},
    {kind:'LAUNCH',outcome:'BLOCKED',decision:'BLOCK',reasons:['Maximum concurrent RUNNING experiments has been reached']},
    {kind:'GROWTH_CONTROL',outcome:'CONTINUED',decision:'CONTINUE',reasons:['Two saved replies; gather more conversion evidence']},
  ];
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data});t.after(ui.close);
  ui.d.querySelector('[data-workspace-section=strategy]').click();await flush();
  const summary=ui.d.getElementById('workspace-strategy-summary').textContent;
  assert.match(summary,/Two saved replies/);assert.doesNotMatch(summary,/PRIVATE|UUID|RUNNING|evaluation failed/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

for(const persistent of [false,true])test(`workspace timeout recovery is bounded and read only (${persistent?'persistent':'temporary'})`,async t=>{
  let timed=0;
  const ui=await open('/workspace',{respond(call){
    if(call.url==='/customer/workspace/project-1'&&call.timed){
      timed++;
      if(persistent||timed===1)throw Object.assign(new Error('timeout'),{name:'AbortError'});
    }
  }});t.after(ui.close);
  assert.equal(timed,2);
  assert.equal(ui.d.getElementById('workspace').classList.contains('hidden'),persistent);
  if(persistent)assert.equal(ui.d.getElementById('workspace-loading-actions').classList.contains('hidden'),false);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

for(const method of ['close','escape'])test(`profile ${method} returns to Telegram settings rather than Overview`,async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:manageRespond(manageChannels())});t.after(ui.close);await enterTelegram(ui);
  ui.d.querySelector('[data-v3-profile]').click();await flush();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');assert.equal(modal.open,true);
  if(method==='close')modal.querySelector('[data-v3-close]').click();else modal.dispatchEvent(new ui.w.Event('cancel',{cancelable:true}));
  await flush();assert.match(ui.w.location.hash,/^#\/channels\?/);assert.equal(modal.open,false);
  assert.equal(ui.d.querySelector('[data-tab-panel=channels]').classList.contains('hidden'),false);
  assert.equal(ui.d.querySelector('.channel-manage-telegram').hidden,false);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('subcent spending is consistent in Home, Results, Activity and the balance equation',async t=>{
  const data=acquisitionFixture();Object.assign(data.autopilot.growth_balance,{funded_usd:10,used_usd:.001,reserved_usd:0,available_usd:9.999,acquisition_spend_usd:0,management_fee_usd:0,execution_fee_usd:.001});
  for(const p of Object.values(data.performance.periods))p.spent_usd=.001;
  data.performance.all_time_spent_usd=.001;
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data});t.after(ui.close);
  assert.equal(ui.d.getElementById('growth-spend').textContent,'$0.001');
  assert.equal(ui.d.querySelector('.growth-budget [data-mirror="metric-balance"]').textContent,'$9.999');
  assert.match(ui.d.getElementById('workspace-balance-entry').textContent,/\$9\.999/);
  assert.match(ui.d.getElementById('customer-economics').textContent,/Total spent · all time\$0\.001/);
  assert.match(ui.d.getElementById('customer-economics').textContent,/Channel execution fees\$0\.001/);
  assert.equal(ui.calls.some(c=>c.url.endsWith('/distribution-economics')),false);
  ui.d.getElementById('growth-balance-details').click();await flush();
  assert.match(ui.d.getElementById('workspace-evidence-dialog').textContent,/\$10\.00 added = \$0\.001 spent \+ \$0\.00 reserved \+ \$9\.999 available/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('rolling publication limit remains separate from search schedule and worker outcome',async t=>{
  const data=acquisitionFixture();data.autopilot.autopilot_status='ACTIVE';const status=activityExample();
  status.execution={state:'NOT_RECORDED',message:'No publishing check recorded.'};
  status.publishing={state:'WAITING_LIMIT',max_publishes_per_day:1,next_allowed_at:new Date(Date.now()+3600000).toISOString(),message:'Waiting for the rolling 24-hour publication limit.'};
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,respond:c=>c.url.endsWith('/telegram-discovery')?{activity:status,stages:[]}:undefined});t.after(ui.close);
  assert.match(ui.d.querySelector('#growth-dashboard .telegram-publishing-status').textContent,/rolling 24-hour.*Next publication check allowed after/);
  assert.match(ui.d.getElementById('growth-run-title').textContent,/Next search/);
  assert.match(ui.d.querySelector('#growth-dashboard .telegram-activity-outcome').textContent,/No publishing check/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

for(const persistent of [false,true])test(`channel timeout recovers separately while the workspace stays open (${persistent})`,async t=>{
  let reads=0, retry=false;
  const ui=await open('/workspace',{query:'?project=project-1',respond(c){
    if(c.url.endsWith('/channels')){reads++;if(!retry&&(persistent||reads===1))throw Object.assign(new Error('timeout'),{name:'AbortError'});return channels;}
  }});t.after(ui.close);await flush();
  assert.equal(ui.d.getElementById('workspace').classList.contains('hidden'),false);
  assert.equal(reads,2);
  if(persistent){
    assert.match(ui.d.getElementById('channel-snapshot').textContent,/could not be read/);
    retry=true;ui.d.querySelector('[data-retry-channel-controls]').click();await flush();await flush();
    assert.equal(reads,3);assert.equal(ui.d.querySelector('[data-retry-channel-controls]'),null);
  }
  assert.equal(ui.calls.filter(c=>c.url==='/customer/workspace/project-1').length,1);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('pending channels do not hide results and a late response cannot restore another project',async t=>{
  let finish;
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond(c){if(c.url==='/customer/workspace/project-1/channels')return new Promise(resolve=>{finish=resolve;});if(c.url.endsWith('/channels'))return [];if(c.url==='/customer/workspace/other'){const d=acquisitionFixture();d.project={...d.project,project_id:'other'};return d;}}});t.after(ui.close);
  assert.equal(ui.d.getElementById('workspace').classList.contains('hidden'),false);
  assert.match(ui.d.getElementById('channel-snapshot').textContent,/Reading channel controls/);
  assert.equal(ui.d.getElementById('growth-customers').textContent,'12');
  ui.w.history.replaceState({},'', '/workspace?project=other');ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading',{detail:{projectId:'other'}}));
  finish(channels);await flush();await flush();
  assert.equal(ui.d.getElementById('channel-snapshot').textContent.includes('TELEGRAM'),false);
  assert.equal(mutations(ui).length,0);
});

for(const kind of ['elapsed','paused'])test(`publishing limit ${kind} does not remain a future promise`,async t=>{
  const data=acquisitionFixture();data.autopilot.autopilot_status=kind==='paused'?'PAUSED':'ACTIVE';const status=activityExample();
  status.publishing={state:'WAITING_LIMIT',max_publishes_per_day:1,next_allowed_at:new Date(Date.now()-1000).toISOString(),message:'Waiting for the rolling limit.'};
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,respond:c=>c.url.endsWith('/telegram-discovery')?{activity:status,stages:[]}:undefined});t.after(ui.close);
  const text=ui.d.querySelector('#growth-dashboard .telegram-publishing-status').textContent;
  assert.match(text,kind==='paused'?/publication is paused/:/window has elapsed.*new publishing check/);
  assert.doesNotMatch(text,/allowed after/);assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('v3 placement explanations stay readable without turning a technical score into approval',async t=>{
  const data=acquisitionFixture();data.performance.periods['7'].publications[0].preparation_basis.placement_reason='TELEGRAM observed audience evidence: confidence=LOW; fit=0.00';
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,respond:c=>c.url.endsWith('/research-communities')?[{title:'Saved lead',community_url:'https://t.me/example',rationale:'TELEGRAM observed audience evidence: fit=0.00',audience_fit:0,confidence_score:30}]:undefined});t.after(ui.close);
  ui.d.querySelector('[data-workspace-section=activity]').click();await flush();ui.d.querySelector('[data-design-result=progress]').click();await flush();
  const research=ui.d.getElementById('research-communities-panel');
  assert.match(research.textContent,/readable audience-fit explanation/);assert.doesNotMatch(research.textContent,/fit=|Confidence 30/);
  ui.d.querySelector('.ws-nav [data-tab=activity]').click();await flush();ui.d.querySelector('[data-v3-publication="published-0"]').click();await flush();
  const modal=ui.d.getElementById('workspace-evidence-dialog');assert.match(modal.textContent,/not retained at preparation/);assert.doesNotMatch(modal.textContent,/fit=|confidence=LOW/);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('late channel adapter reuses the saved project snapshot before showing Telegram settings',async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),lateChannelAdapter:true,respond:manageRespond(manageChannels())});t.after(ui.close);
  await enterTelegram(ui);
  assert.doesNotMatch(ui.d.querySelector('.channel-manage-telegram').textContent,/Project status unavailable/);
  assert.match(ui.d.querySelector('.channel-manage-telegram').textContent,/Partizan is paused/);
  assert.equal(ui.calls.filter(c=>c.url==='/customer/workspace/project-1').length,1);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('a failed channel refresh removes previously editable Telegram settings until a fresh read succeeds',async t=>{
  const failures={};const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:manageRespond(manageChannels()),fail:failures});t.after(ui.close);await enterTelegram(ui);
  assert.notEqual(ui.d.querySelector('[data-telegram-channel-mode]'),null);
  failures['/customer/workspace/project-1/channels']=503;
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:community-action-updated',{detail:{projectId:'project-1'}}));
  await flush();await flush();
  assert.equal(ui.d.querySelector('[data-telegram-channel-mode]'),null);
  assert.match(ui.d.getElementById('channel-snapshot').textContent,/could not be read/);
  delete failures['/customer/workspace/project-1/channels'];ui.d.querySelector('[data-retry-channel-controls]').click();await flush();await flush();
  await enterTelegram(ui);assert.notEqual(ui.d.querySelector('[data-telegram-channel-mode]'),null);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

for(const policy of [undefined,'REQUIRE_APPROVAL','AUTOMATIC'])test(`Telegram consent separates saved transport permission from review policy (${policy||'legacy'})`,async t=>{
  const ui=await open('/workspace',{query:'?project=project-1',respond:manageRespond(manageChannels(),c=>c.url.endsWith('/telegram/automation')?{...managePermission,review_policy:policy}:undefined)});t.after(ui.close);
  await enterTelegram(ui);
  const details=ui.d.querySelector('.channel-manage-limits');details.open=true;
  const panel=ui.d.querySelector('.channel-manage-telegram').textContent;
  if(policy==='AUTOMATIC')assert.match(panel,/Automatic acquisition|automatic/i);
  else{
    assert.match(panel,/manual approval|requires your approval|review required/i);
    assert.doesNotMatch(panel,/authorize Partizan to prepare, approve and publish/i);
  }
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('a blocked community retains audience confirmation but cannot present its old post as an active target',async t=>{
  const rows=[{community_id:'blocked',title:'Known audience',handle:'example',community_url:'https://t.me/example',audience_decision:'CONFIRMED',last_post_url:'https://t.me/example/99',snapshot_state:'CHECKED',write_access_state:'BLOCKED',write_access_detail:'This account cannot write in this community.'}];
  const ui=await open('/workspace',{query:'?project=project-1',respond:c=>c.url.endsWith('/telegram-communities')?rows:undefined});t.after(ui.close);
  const panel=ui.d.getElementById('tg-saved-list');assert.match(panel.textContent,/Audience confirmed/);assert.match(panel.textContent,/Writing blocked|cannot write/);
  assert.equal(panel.querySelector('a[href="https://t.me/example/99"]'),null);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('Strategy disclosure reveals late saved communities after moving their route visibility to its wrapper',async t=>{
  let resolveCommunities;
  const rows=[{community_id:'blocked-access',title:'Known audience',handle:'example',community_url:'https://t.me/example',audience_decision:'CONFIRMED',snapshot_state:'CHECKED',write_access_state:'BLOCKED',write_access_detail:'This account cannot write here.'}];
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:c=>c.url.endsWith('/telegram-communities')?new Promise(resolve=>{resolveCommunities=resolve;}):undefined});t.after(ui.close);
  resolveCommunities(rows);await flush();await flush();
  ui.d.querySelector('[data-workspace-section=strategy]').click();await flush();
  const panel=ui.d.getElementById('telegram-communities-panel'),archive=panel.closest('.v3-strategy-archive');
  assert.equal(archive.open,false);
  archive.querySelector('summary').click();await flush();
  assert.equal(archive.open,true);
  assert.equal(panel.closest('[data-design-hidden], [hidden]'),null,'an open Strategy disclosure must not retain the old child route mask');
  assert.match(panel.textContent,/Audience confirmed/);assert.match(panel.textContent,/Writing blocked/);
  ui.d.querySelector('[data-workspace-section=activity]').click();await flush();
  assert.equal(archive.hasAttribute('data-design-hidden'),true,'the wrapper still owns route visibility');
  ui.d.querySelector('[data-workspace-section=strategy]').click();await flush();
  assert.equal(panel.closest('[data-design-hidden], [hidden]'),null);
  assert.equal(mutations(ui).length,0);assert.deepEqual(ui.errors,[]);
});

test('a waiting group draft names the destination, account and check without enabling sending', async t => {
  const draft = {
    action_id: 'group-preview', platform: 'TELEGRAM', action_type: 'STANDALONE_POST', action_status: 'PREPARED',
    opportunity_title: 'https://t.me/example_group', target_url: 'https://t.me/example_group', content_text: 'Message for review',
    review_only: true, review_queue_eligible: true, review_edit_allowed: true, review_publish_allowed: false,
    review_blocker_code: 'WAITING_FOR_GROUP_ACCESS', review_destination_title: 'Example group',
    review_sender_label: '@example_sender', review_access_checked_at: '2026-12-11T14:51:00Z',
  };
  const ui = await open('/workspace', { fixture: acquisitionFixture(), respond: call => {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/community-actions')) return [draft];
  } });
  t.after(ui.close);
  const {d,w} = ui;
  assert.equal(d.getElementById('workspace-next-review').dataset.reviewReady, 'false');
  assert.equal(d.getElementById('workspace-next-review-title').textContent, 'Example group');
  d.querySelector('.ws-nav [data-workspace-section=review]').click();
  await flush();
  const queue = d.getElementById('workspace-review-queue');
  assert.match(queue.textContent, /Waiting for group access check/);
  assert.equal(d.getElementById('task-review-badge').hidden, true);
  assert.match(queue.textContent, /@example_sender/);
  d.querySelector('[data-review-filter=ready]').click();
  assert.equal(d.getElementById('review-filter-empty').hidden, false);
  d.querySelector('[data-review-filter=all]').click();
  assert.doesNotMatch(queue.textContent, /https:\/\/t\.me\//);
  queue.querySelector('[data-review-community-action]').click();
  const destination = d.querySelector('.community-action-destination');
  assert.equal(destination.querySelector('strong').textContent, 'Example group');
  assert.equal(destination.querySelectorAll('a').length, 1);
  assert.equal(destination.querySelector('a').href, draft.target_url);
  assert.match(destination.textContent, /@example_sender/);
  assert.equal(destination.querySelector('time').dateTime, '2026-12-11T14:51:00.000Z');
  assert.equal(d.getElementById('community-action-edit').value, draft.content_text);
  assert.match(d.getElementById('community-action-policy-note').textContent, /fresh access check/);
  for (const id of ['publish', 'confirm-label', 'setup']) assert.equal(d.getElementById('community-action-' + id).hidden, true);
  for (const id of ['save', 'skip', 'close', 'checks']) assert.equal(d.getElementById('community-action-' + id).hidden, false);
  d.getElementById('community-action-checks').click(); await flush();
  assert.equal(d.getElementById('design-page-title').textContent, 'Activity');
  assert.match(w.location.hash, /#\/activity\/progress/);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('sidebar review queue only surfaces current drafts; editing clears confirmation and only saves the draft', async t => {
  const draft = { action_id:'ready', platform:'TELEGRAM', action_type:'STANDALONE_POST', action_status:'PREPARED',
    review_queue_eligible:true, review_edit_allowed:true, review_publish_allowed:true, opportunity_title:'Telegram group',
    target_url:'https://t.me/example_group', content_text:'Saved text.' };
  const old = {...draft, action_id:'old', review_queue_eligible:false, review_edit_allowed:false, review_publish_allowed:false, opportunity_title:'Older plan'};
  const waiting = {...draft, action_id:'waiting', review_publish_allowed:false, review_blocker_code:'WAITING_FOR_GROUP_ACCESS',
    opportunity_title:'Group awaiting access', prepared_at:'2026-12-11T14:51:00Z'};
  const ui = await open('/workspace', { fixture:acquisitionFixture(), respond: call => {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/community-actions')) return [waiting, draft, old];
    if (call.url.endsWith('/ready/draft')) { draft.content_text = call.body.edited_text; return {status:'PREPARED'}; }
  } }); t.after(ui.close);
  const {d,w}=ui;
  assert.equal(d.getElementById('task-review-badge').textContent, '1');
  assert.equal(d.getElementById('workspace-next-review').dataset.reviewReady, 'true');
  assert.equal(d.getElementById('workspace-next-review-open').dataset.reviewCommunityAction, 'ready');
  d.querySelector('.ws-nav [data-workspace-section=review]').click(); await flush();
  assert.match(w.location.hash, /#\/review/);
  const queue=d.getElementById('workspace-review-queue');
  assert.match(queue.textContent, /Telegram group/); assert.doesNotMatch(queue.textContent,/Older plan/);
  assert.match(queue.textContent, /Ready for your confirmation.*Waiting for group access check/s);
  assert.equal(queue.querySelectorAll('blockquote').length, 2);
  assert.equal(queue.querySelector('blockquote').textContent, draft.content_text);
  const filters = d.getElementById('review-toolbar');
  assert.match(filters.textContent, /Ready · 1.*Waiting · 1/s);
  filters.querySelector('[data-review-filter=waiting]').click();
  assert.equal(queue.querySelector('[data-draft-state=ready]').hidden, true);
  assert.equal(queue.querySelector('[data-draft-state=waiting]').hidden, false);
  filters.querySelector('[data-review-filter=ready]').click();
  assert.equal(queue.querySelector('[data-draft-state=waiting]').hidden, true);
  assert.equal(queue.querySelector('[data-draft-state=ready]').hidden, false);
  assert.equal(mutations(ui).length, 0);
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-review').textContent, /not a reply/);
  assert.equal(d.getElementById('community-action-publish').textContent, 'Send to group');
  d.getElementById('community-action-confirm').click();
  const field=d.getElementById('community-action-edit');
  field.value='Updated exact text.'; field.dispatchEvent(new w.Event('input'));
  assert.equal(d.getElementById('community-action-confirm').checked, false);
  assert.equal(d.getElementById('community-action-publish').disabled, true);
  d.getElementById('community-action-save').click(); await flush(); await flush();
  assert.deepEqual(mutations(ui).map(call => [call.method, call.url, call.body]), [
    ['PATCH','/customer/workspace/project-1/telegram/actions/ready/draft',{expected_target_url:draft.target_url,expected_content_text:'Saved text.',edited_text:'Updated exact text.'}],
  ]);
  assert.deepEqual(ui.errors, []);
});

const rcUrl = '/customer/workspace/project-1/results-connection';
const rcInitial = {
  product_id:'product-1', asset_type:null, event_type:null, status:'not_connected', key_configured:false,
  test_url:'/v1/products/product-1/results-connection/test', live_url:'/v1/products/product-1/distribution-events',
};
async function expandResultSetup(ui) {
  openResults(ui); await flush();
  ui.d.getElementById('results-connection').open = true; await flush();
}
test('Connect results is optional, suggests the project bot and distinguishes a test, zero and live results', async t => {
  const data = acquisitionFixture();
  data.project.product_link = 'https://t.me/ExampleProductBot';
  let saved = {...rcInitial};
  const ui = await open('/workspace', {fixture:data, respond(call) {
    if (call.url === rcUrl) {
      if (call.method === 'PUT') saved = {...saved,...call.body,status:'awaiting_test',live_count:0,
        bot_test_link:'https://t.me/ExampleProductBot?start=ptz_test_A'};
      return saved;
    }
    if (call.url === rcUrl + '/key') return {event_key:'server-test-key'};
  }});
  t.after(ui.close);
  const el = id => ui.d.getElementById(id);
  assert.deepEqual(mutations(ui), []);
  assert.equal(ui.calls.filter(call => call.url === rcUrl && call.method === 'GET').length, 1);
  assert.equal(el('workspace-goal-warning').hidden, true);
  await expandResultSetup(ui);
  assert.equal(el('rc-asset').value, 'bot');
  assert.equal(el('rc-goal').value, 'BOT_START');
  assert.equal(el('rc-bot-url').value, data.project.product_link);
  assert.equal(el('rc-setup').hidden, true);
  assert.deepEqual(mutations(ui), []);
  submit(ui, 'rc-form'); await flush();
  assert.deepEqual(mutations(ui).map(c => [c.method,c.body]), [['PUT',{asset_type:'bot',event_type:'BOT_START',bot_url:data.project.product_link}]]);
  assert.match(el('rc-summary').textContent, /Waiting for the first test/);
  assert.equal(el('rc-count').hidden, true);
  assert.match(el('rc-guide').textContent, /ptz_test_/);
  assert.equal(el('rc-test-link').href, saved.bot_test_link);
  assert.equal(el('rc-key-value').value, '');
  el('rc-key').click(); await flush();
  assert.equal(el('rc-key-value').value, 'server-test-key');
  assert.ok(!el('rc-guide').textContent.includes('server-test-key'));
  el('results-connection').open = false; await flush();
  assert.equal(el('rc-key-value').value, '');
  el('results-connection').open = true; await flush();
  el('rc-key').click(); await flush();
  assert.equal(el('rc-replace').hidden, false);
  assert.equal(ui.calls.filter(call => call.url.endsWith('/results-connection/key')).length, 1);
  el('rc-cancel-key').click();
  saved = {...saved, status:'verified', key_configured:true, verified_at:'2026-03-16T10:01:00Z'};
  el('rc-check').click(); await flush();
  assert.match(el('rc-summary').textContent, /Test received/);
  assert.match(el('rc-status').textContent, /Last test/);
  assert.equal(el('rc-count').hidden, false);
  assert.match(el('rc-count').textContent, /: 0$/);
  saved = {...saved, status:'receiving', last_live_at:'2026-03-16T12:01:00Z',live_count:2,counts_by_source:{TELEGRAM:2}};
  el('rc-check').click(); await flush();
  assert.match(el('rc-count').textContent, /Telegram 2/);
  assert.match(el('rc-status').textContent, /Last live event/);
  assert.ok(!ui.calls.some(call => call.url.includes('/distribution-events') || call.url.includes('/results-connection/test')));
  assert.deepEqual(ui.errors, []);
});

test('A pending event key cannot reappear after workspace access is lost', async t => {
  let finish;
  const ui = await open('/workspace', {fixture:acquisitionFixture(), respond(call) {
    if (call.url === rcUrl) return {...rcInitial,asset_type:'bot',event_type:'BOT_START',bot_url:'https://t.me/ExampleBot',status:'awaiting_test'};
    if (call.url === rcUrl + '/key') return new Promise(resolve => {finish = resolve;});
  }});
  t.after(ui.close);
  await expandResultSetup(ui);
  ui.d.getElementById('rc-key').click(); await flush();
  assert.equal(typeof finish, 'function');
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-refresh-failed', {detail:{projectId:'project-1',accessLost:true}}));
  finish({event_key:'previous-project-key'}); await flush();
  assert.equal(ui.d.getElementById('rc-key-value').value, '');
  assert.equal(ui.d.getElementById('results-connection').open, false);
});

test('Website OAuth returns to the expanded owner results panel and a failure can be retried', async t => {
  const fail = {[rcUrl]:503};
  const ui = await open('/workspace', {query:'?project=project-1#/results/connect',fixture:acquisitionFixture(),fail,respond(call) {
    if (call.url === rcUrl) return {...rcInitial,asset_type:'website',event_type:'SIGNUP',status:'awaiting_test'};
    if (call.url === rcUrl + '/analytics') return {available_providers:['ga4'],authorized:false};
  }});
  t.after(ui.close);
  const el = id => ui.d.getElementById(id);
  assert.equal(el('results-connection').open, true);
  assert.equal(el('rc-retry').hidden, false);
  delete fail[rcUrl];
  el('rc-retry').click(); await flush();
  assert.equal(el('rc-asset').value, 'website');
  assert.match(el('rc-connectors').textContent, /Google Analytics/);
  el('rc-asset').value = 'channel'; el('rc-asset').dispatchEvent(new ui.w.Event('change'));
  assert.equal(el('rc-goal').value, 'JOIN');
  assert.equal(el('rc-bot-label').hidden, true);
  assert.equal(el('rc-setup').hidden, true);
  assert.deepEqual(mutations(ui), []);
});

test('Projects without a product can still use Results and have a route to complete the product brief', async t => {
  const ui = await open('/workspace', {fixture:acquisitionFixture(),respond:call => call.url === rcUrl ? {...rcInitial, product_id:null} : undefined});
  t.after(ui.close);
  await expandResultSetup(ui);
  assert.equal(ui.d.getElementById('rc-form').hidden, true);
  assert.equal(ui.d.getElementById('rc-project').hidden, false);
  assert.match(ui.d.getElementById('rc-summary').textContent, /product brief/);
  ui.d.getElementById('rc-project').click(); await flush();
  assert.ok(!ui.calls.some(call => call.url === rcUrl && call.method !== 'GET'));
});

test('A collapsed connection keeps website and native Telegram results unknown until their provider is read', async t => {
  for (const [asset, goal, suffix, response, received] of [
    ['website','SIGNUP','/analytics',{provider:'ga4',authorized:true,available_providers:['ga4'],goal:'sign_up',property_id:'12',report:{start_date:'2026-03-01',end_date:'2026-03-30',received_at:'2026-03-30T12:00:00Z',total:7,by_source:[]}},/report received/],
    ['channel','JOIN','/telegram-membership',{available:true,chat_title:'Demo channel',chat_type:'channel',links:[],last_join_at:'2026-03-30T12:00:00Z'},/Latest confirmed join/],
  ]) {
    const ui = await open('/workspace', {fixture:acquisitionFixture(),respond(call) {
      if (call.url === rcUrl) return {...rcInitial,asset_type:asset,event_type:goal,status:'awaiting_test'};
      if (call.url === rcUrl + suffix) return response;
    }});
    t.after(ui.close);
    openResults(ui); await flush();
    const card = ui.d.getElementById('results-connection'), summary = ui.d.getElementById('rc-summary');
    assert.equal(card.open, false);
    assert.match(summary.textContent, /View connected sources/);
    assert.doesNotMatch(summary.textContent, /Waiting|No (events|results)|0 results/i);
    assert.ok(!ui.calls.some(call => call.url === rcUrl + suffix));
    card.open = true; await flush();
    assert.match(summary.textContent, received);
  }
});

test('publication rating loads exact text and saves or revises from Activity and Results', async t => {
  const action = {
    action_id: 'published-0', platform: 'TELEGRAM', action_type: 'COMMENT', action_status: 'EXECUTED',
    content_text: 'List preview', publication_rating_available: true, execution_at: '2026-11-26T12:00:00Z',
  };
  const path = '/customer/workspace/project-1/publications/published-0/rating';
  const review = {action_id: action.action_id, content_version: 'version-1', content_text: '<script>Exact published words</script>', rating: null};
  const ui = await open('/workspace', {
    query: '?project=project-1', fixture: acquisitionFixture(), respond(call) {
      if (call.url.endsWith('/community-actions')) return [action,
        {...action, action_id: 'draft', action_status: 'PREPARED', publication_rating_available: false}];
      if (call.url !== path) return;
      if (call.method === 'PUT') review.rating = {...call.body, revision: review.rating ? 'r2' : 'r1'};
      return review;
    },
  });
  t.after(ui.close);
  const rating = ui.d.getElementById('publication-rating');
  const form = ui.d.getElementById('publication-rating-form');
  const state = ui.d.getElementById('publication-rating-status');
  assert.equal(ui.d.querySelector('[data-rate-publication="draft"]'), null);
  const fromHistory = ui.d.querySelector('[data-rate-publication="published-0"]');
  assert.ok(fromHistory);
  assert.equal(ui.calls.filter(call => call.url === path).length, 0);
  fromHistory.click(); await flush();
  assert.equal(ui.d.getElementById('publication-rating-text').textContent, review.content_text);
  assert.equal(ui.d.querySelector('#publication-rating-text script'), null);
  submit(ui, form.id); await flush();
  assert.equal(mutations(ui).length, 0);
  form.elements.comment.value = '  Too broad ';
  form.querySelector('input[value=down]').click();
  assert.equal(form.elements.suggested_text.disabled, false);
  form.elements.suggested_text.value = 'Be specific.';
  form.elements.suggested_text.dispatchEvent(new ui.w.Event('input', {bubbles:true}));
  await flush();
  assert.deepEqual(mutations(ui).map(call => call.body), [{
    verdict: 'down', comment: '', suggested_text: '', content_version: 'version-1', expected_revision: null,
  }]);
  assert.match(state.textContent, /Rating saved.*unsaved/);
  assert.equal(form.elements.comment.value, '  Too broad ');
  assert.equal(form.elements.suggested_text.value, 'Be specific.');
  submit(ui, form.id); await flush();
  assert.deepEqual(mutations(ui)[1].body, {
    verdict: 'down', comment: 'Too broad', suggested_text: 'Be specific.',
    content_version: 'version-1', expected_revision: 'r1',
  });
  assert.equal(state.textContent, 'Notes saved.');
  rating.querySelector('[data-rating-close]').click();
  ui.d.querySelector('[data-v3-publication="published-0"]').click(); await flush();
  ui.d.querySelector('#workspace-evidence-dialog [data-rate-publication="published-0"]').click(); await flush();
  assert.equal(form.elements.verdict.value, 'down');
  assert.equal(form.elements.comment.value, 'Too broad');
  form.querySelector('input[value=up]').click(); await flush();
  assert.equal(state.textContent, 'Rating saved.');
  assert.deepEqual(mutations(ui)[2].body, {
    verdict: 'up', comment: 'Too broad', suggested_text: 'Be specific.',
    content_version: 'version-1', expected_revision: 'r2',
  });
  assert.deepEqual(mutations(ui).map(call => [call.method, call.url]), Array(3).fill(['PUT', path]));
  assert.deepEqual(ui.errors, []);
});

test('publication rating keeps conflicts explicit and ignores late replies after losing project access', async t => {
  const path = '/customer/workspace/project-1/publications/published-0/rating';
  const review = {action_id: 'published-0', content_version: 'v1', content_text: 'Exact', rating: null};
  const fail = {};
  let release;
  let delay = false;
  const ui = await open('/workspace', {query: '?project=project-1', fixture: acquisitionFixture(), fail,
    async respond(call) {
      if (call.url !== path) return;
      if (delay) await new Promise(resolve => { release = resolve; });
      return review;
    }});
  t.after(ui.close);
  ui.d.querySelector('[data-v3-publication="published-0"]').click(); await flush();
  ui.d.querySelector('#workspace-evidence-dialog [data-rate-publication]').click(); await flush();
  const dialog = ui.d.getElementById('publication-rating'), form = ui.d.getElementById('publication-rating-form');
  const retry = dialog.querySelector('[data-rating-reload]');
  form.elements.comment.value = 'My draft';
  fail[path] = 409;
  form.querySelector('input[value=down]').click(); await flush();
  assert.equal(retry.hidden, false);
  assert.equal(form.elements.comment.value, 'My draft');
  assert.equal(form.querySelector('[type=submit]').disabled, true);
  assert.match(dialog.textContent, /Load the latest version/);
  delete fail[path];
  review.rating = {verdict: 'up', comment: '', suggested_text: 'A new version', revision: 'r2'};
  retry.click(); await flush();
  assert.equal(form.elements.comment.value, 'My draft');
  assert.equal(form.elements.suggested_text.value, 'A new version');
  assert.equal(form.elements.verdict.value, 'up');
  delay = true;
  form.querySelector('input[value=down]').click(); await flush();
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-refresh-failed',
    {detail: {projectId: 'project-1', accessLost: true}}));
  release(); await flush();
  assert.equal(dialog.open, false);
  assert.equal(ui.d.getElementById('publication-rating-text').textContent, '');
  assert.equal(form.elements.comment.value, '');
  assert.equal(mutations(ui).length, 2);
  assert.deepEqual(ui.errors, []);
});

test('channel cards distinguish saved approval mode, account permission and current project activity', async t => {
  const grant = { ...managePermission, max_publishes_per_day: 4, allow_community_joins: true };
  const rows = manageChannels();
  const ui = await open('/workspace', {query:'?project=project-1', respond:manageRespond(rows, call => {
    if (call.url.endsWith('/telegram/automation')) return grant;
  })}); t.after(ui.close);
  const card = () => ui.d.querySelector('#channel-snapshot article[data-platform="TELEGRAM"]');
  const facts = () => Object.fromEntries([...card().querySelectorAll('dt')].map(dt =>
    [dt.textContent, dt.nextElementSibling.textContent]));
  assert.equal(card().querySelector('.channel-live-status').textContent, 'Project paused');
  assert.deepEqual(facts(), {'Selected mode':'After approval', Sender:'@demo_profile', 'Joining groups':'Up to 3 per day', 'Publish limit per 24 hours':'4'});
  const language = ui.d.getElementById('partizan-ui-language');
  language.value = 'ru'; language.dispatchEvent(new ui.w.Event('change', {bubbles:true}));
  await flush();
  assert.equal(card().querySelector('.channel-live-status').textContent, 'Проект на паузе');
  assert.equal(facts()['Выбранный режим'], 'После согласования');
  assert.equal(facts()['Отправитель'], '@demo_profile');
  language.value = 'en'; language.dispatchEvent(new ui.w.Event('change', {bubbles:true}));
  await flush();
  const data = {...fixture, autopilot:{...fixture.autopilot, autopilot_status:'ACTIVE'}};
  const refresh = async () => {
    ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-snapshot', {detail:{projectId:'project-1', data}}));
    await flush(); await flush();
  };
  await refresh();
  assert.equal(card().querySelector('.channel-live-status').textContent, 'Draft preparation enabled');
  grant.status = 'PAUSED'; grant.allow_community_joins = false;
  await refresh();
  assert.equal(card().querySelector('.channel-live-status').textContent, 'Permission paused');
  assert.equal(facts()['Selected mode'], 'After approval');
  await enterTelegram(ui);
  assert.equal(ui.d.querySelector('[data-telegram-automation-enable] [name=allow_community_joins]').checked, false);
  assert.equal(ui.d.querySelector('[data-telegram-automation-enable] [name=max_publishes_per_day]').value, '4');
  assert.equal(mutations(ui).length, 0);
});

test('direct Meta feedback opens the saved creative and sends notes against its exact version', async t => {
  const meta = {...channels[0], platform:'INSTAGRAM', label:'Instagram & Facebook', meta_ad_preview_available:true,
    mode:'OFF', meta_account_mode:'PARTIZAN_MANAGED', meta_ad_preview_enabled:false};
  const preview = {project_id:'project-1', version:'saved-v2', primary_text:'Ad body', headline:'Creative',
    destination_url:'https://example.test/product', image_url:'/v1/public/creative-blobs/test', cta_type:'LEARN_MORE'};
  const ui = await open('/workspace', {query:'?project=project-1', respond:call => {
    if (call.url.endsWith('/channels')) return [meta];
    if (call.url.endsWith('/meta/ad-preview')) return preview;
    if (call.url.endsWith('/meta/ad-preview/feedback')) return {version:preview.version, feedback:call.body.feedback};
  }}); t.after(ui.close);
  const button = ui.d.querySelector('#channel-snapshot [data-preview-feedback]');
  button.click(); await flush();
  const dialog = ui.d.getElementById('meta-ad-preview');
  assert.ok(dialog.open); assert.ok(dialog.querySelector('details').open);
  const layout = dialog.querySelector('[data-preview-feed="FACEBOOK"]');
  layout.click();
  assert.equal(layout.getAttribute('aria-pressed'), 'true');
  assert.equal(dialog.querySelector('article').dataset.feed, 'FACEBOOK');
  assert.equal(dialog.querySelector('[data-preview-detail=placement]').textContent, 'Not selected');
  assert.equal(dialog.querySelector('[data-preview-field=text]').textContent, preview.primary_text);
  assert.equal(dialog.querySelector('img').getAttribute('src'), 'https://partizan.example/v1/public/creative-blobs/test');
  const note = dialog.querySelector('textarea');
  assert.equal(ui.d.activeElement, note);
  assert.deepEqual(mutations(ui), []);
  note.value = 'Use the product name.'; note.dispatchEvent(new ui.w.Event('input', {bubbles:true}));
  dialog.querySelector('form').dispatchEvent(new ui.w.Event('submit', {bubbles:true,cancelable:true}));
  await flush();
  assert.deepEqual(mutations(ui).map(call => [call.url, call.body]), [
    ['/customer/workspace/project-1/meta/ad-preview/feedback',{version:'saved-v2',feedback:'Use the product name.'}]
  ]);
});

test('editing an enabled Telegram permission requires confirmation and saves only the two scopes', async t => {
  const grant = {...managePermission, max_publishes_per_day:4, allow_community_joins:false};
  const ui = await open('/workspace', {query:'?project=project-1', respond:manageRespond(manageChannels(), call => {
    if (!call.url.endsWith('/telegram/automation')) return;
    if (call.method === 'PUT') Object.assign(grant, {max_publishes_per_day:call.body.max_publishes_per_day,
      allow_community_joins:call.body.allow_community_joins});
    return grant;
  })}); t.after(ui.close);
  await enterTelegram(ui);
  const form = ui.d.querySelector('.telegram-grant-edit [data-telegram-automation-enable]');
  assert.equal(form.elements.max_publishes_per_day.value, '4');
  assert.equal(form.elements.allow_community_joins.checked, false);
  form.elements.allow_community_joins.checked = true;
  form.elements.max_publishes_per_day.value = '3';
  const save = () => form.dispatchEvent(new ui.w.Event('submit', {bubbles:true, cancelable:true}));
  save(); await flush();
  assert.deepEqual(mutations(ui), []);
  form.elements.confirm_client_owned_execution.checked = true;
  save(); save(); await flush(); await flush();
  assert.deepEqual(mutations(ui).map(call => [call.method, call.url, call.body]), [
    ['PUT','/customer/workspace/project-1/telegram/automation',{
      confirm_client_owned_execution:true, allow_community_joins:true, max_publishes_per_day:3,
    }],
  ]);
  assert.equal(ui.d.querySelector('.telegram-grant-edit [name=allow_community_joins]').checked, true);
});

test('workspace language switch preserves authored data, updates new controls, and restores English', async t => {
  const item = {
    action_id: 'localized-ui-draft', platform: 'TELEGRAM', action_type: 'STANDALONE_POST', action_status: 'PREPARED',
    opportunity_title: 'Review draft', target_url: 'https://t.me/example_group', content_text: 'Overview',
    review_only: true, review_queue_eligible: true, review_edit_allowed: true, review_publish_allowed: false,
  };
  const ui = await open('/workspace', {query: '?project=project-1', fixture: acquisitionFixture(), respond: call => {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/community-actions')) return [item];
  }});
  t.after(ui.close);
  const {d, w} = ui;
  const picker = d.getElementById('partizan-ui-language');
  const switchTo = async language => {
    picker.value = language;
    picker.dispatchEvent(new w.Event('change', {bubbles:true}));
    await flush();
  };
  assert.equal(picker.value, 'en');
  await switchTo('ru');
  assert.equal(d.documentElement.lang, 'ru');
  const changedLimit = 'The launch limit changed. Refresh and review the current amount.';
  assert.equal(w.PartizanLocale.copy(changedLimit), 'Лимит уже изменился. Загрузите текущие настройки и проверьте сумму.');
  assert.equal(w.PartizanLocale.copy('The proposed paid action exceeds the remaining launch limit including fees.'),
    'Стоимость предложенного действия с комиссией превышает остаток лимита запуска.');
  assert.equal(w.PartizanLocale.copy('Overview'), 'Overview', 'a supplied title stays in the source language');
  assert.equal(picker.getAttribute('aria-label'), 'Язык интерфейса');
  assert.equal(w.localStorage.getItem('partizan-workspace-ui-language'), 'ru');
  const overview = d.querySelector('.ws-nav [data-tab="overview"]');
  assert.equal(overview.textContent, 'Обзор');
  assert.equal(w.PartizanLocale.originalText(overview), 'Overview');
  d.querySelector('.ws-nav [data-workspace-section=review]').click();
  await flush();
  const opener = d.querySelector('#workspace-review-queue [data-review-community-action]');
  assert.equal(opener.textContent, 'Что мешает отправке');
  opener.click();
  await flush();
  const draft = d.getElementById('community-action-edit');
  assert.equal(draft.value, 'Overview');
  assert.equal(draft.getAttribute('aria-label'), 'Текст сообщения');
  assert.equal(d.querySelector('.community-action-destination > strong').textContent, 'Review draft');
  draft.value = 'My unsaved edit';
  await switchTo('en');
  assert.equal(overview.textContent, 'Overview');
  assert.equal(d.querySelector('#workspace-review-queue [data-review-community-action]').textContent, 'What blocks sending?');
  assert.equal(draft.value, 'My unsaved edit');
  assert.equal(picker.getAttribute('aria-label'), 'Interface language');
  assert.deepEqual(ui.errors, []);
});

test('wallet spending limit previews a separate ceiling and changes only after the server confirms the exact amount', async t => {
  const data = acquisitionFixture();
  const b = data.autopilot.growth_balance;
  Object.assign(b, {launch_limit_usd:null, launch_limit_remaining_usd:null, spendable_usd:61.6});
  let release;
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond:call => {
    if (call.url.endsWith('/spending-limit')) return new Promise(resolve => {
      release = () => resolve({...b, launch_limit_usd:50.25, launch_limit_remaining_usd:11.85, spendable_usd:11.85});
    });
  }}); t.after(ui.close);
  ui.d.getElementById('workspace-balance-entry').click(); await flush();
  const wallet = ui.d.getElementById('workspace-evidence-dialog');
  assert.match(wallet.querySelector('.launch-limit-wallet').textContent,/Not set/);
  wallet.querySelector('[data-v3-edit-limit]').click();
  const editor = ui.d.getElementById('workspace-spending-limit');
  const submitLimit = () => editor.querySelector('form').dispatchEvent(new ui.w.Event('submit',{bubbles:true,cancelable:true}));
  editor.querySelector('[name=amount]').value='38.39'; submitLimit();
  assert.match(editor.querySelector('[role=status]').textContent,/38.40/);
  editor.querySelector('[name=amount]').value='50,25'; submitLimit();
  assert.equal(editor.querySelector('[type=submit]').disabled,true);
  submitLimit(); assert.deepEqual(mutations(ui),[]);
  editor.querySelector('[name=confirm]').click();
  submitLimit(); submitLimit();
  await flush(); assert.equal(mutations(ui).length,1);
  assert.match(wallet.querySelector('.launch-limit-wallet').textContent,/Not set/);
  assert.deepEqual(mutations(ui)[0].body,{limit_usd:50.25,previous_limit_usd:null,confirm_limit:true});
  release(); await flush();
  assert.match(editor.textContent,/Spending limit saved/);
  assert.match(wallet.querySelector('.launch-limit-wallet').textContent,/\$50\.25/);
  assert.match(wallet.querySelector('.launch-limit-wallet').textContent,/\$11\.85/);
  assert.match(wallet.querySelector('.v3-metrics').textContent,/\$61\.60/);
  assert.match(ui.d.getElementById('funding-scope').textContent, /Adding funds keeps the launch spending limit at \$50\.25/);
  assert.match(ui.d.getElementById('spend-confirm').parentElement.textContent, /subject to any launch spending limit/);
  assert.equal(mutations(ui).length,1); assert.deepEqual(ui.errors,[]);
});

test('a concurrent limit change must be reread and explicitly confirmed against the new previous amount', async t => {
  const data=acquisitionFixture();
  Object.assign(data.autopilot.growth_balance,{launch_limit_usd:50,launch_limit_remaining_usd:11.6,spendable_usd:11.6});
  const failures={};
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,fail:failures,respond:call=>{
    if(call.url.endsWith('/spending-limit'))return {...data.autopilot.growth_balance,launch_limit_usd:65,launch_limit_remaining_usd:26.6,spendable_usd:26.6};
  }});t.after(ui.close);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:open-spending-limit',{detail:{projectId:'project-1'}}));
  const editor=ui.d.getElementById('workspace-spending-limit');
  const submitLimit=()=>editor.querySelector('form').dispatchEvent(new ui.w.Event('submit',{bubbles:true,cancelable:true}));
  const lang=ui.d.getElementById('partizan-ui-language');
  lang.value='ru';lang.dispatchEvent(new ui.w.Event('change',{bubbles:true}));
  assert.match(editor.textContent,/Лимит расходов на запуск/);
  editor.querySelector('[name=amount]').value='65';submitLimit();
  const path='/customer/workspace/project-1/spending-limit';
  failures[path]=409;editor.querySelector('[name=confirm]').click();submitLimit();await flush();
  assert.equal(editor.querySelector('[type=submit]'),null);
  assert.equal(mutations(ui)[0].body.previous_limit_usd,50);
  data.autopilot.growth_balance.launch_limit_usd=60;delete failures[path];
  editor.querySelector('[data-limit-reload]').click();await flush();
  assert.equal(editor.querySelector('[name=amount]').value,'65');
  submitLimit();assert.equal(editor.querySelector('[name=confirm]').checked,false);
  editor.querySelector('[name=confirm]').click();submitLimit();await flush();
  assert.match(editor.textContent,/Лимит расходов сохранён/);
  assert.deepEqual(mutations(ui).map(c=>c.body.previous_limit_usd),[50,60]);
  assert.deepEqual(ui.errors,[]);
});

test('budget settings keep the launch limit accessible when the results view is unavailable', async t => {
  const b={...balance,reserved_usd:0,launch_limit_usd:70,launch_limit_remaining_usd:23.8,spendable_usd:23.8};
  const data={...fixture,autopilot:{...fixture.autopilot,growth_balance:b}};
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data});t.after(ui.close);
  const controls=ui.d.querySelector('.balance-card .launch-limit-wallet');
  assert.equal(controls.hidden,false);assert.match(controls.textContent,/\$23\.80/);
  controls.querySelector('button').click();
  const editor=ui.d.getElementById('workspace-spending-limit');
  assert.equal(editor.open,true);assert.equal(editor.querySelector('[name=amount]').value,'70');
  editor.querySelector('[data-limit-close]').click();
  assert.equal(editor.open,false);assert.deepEqual(mutations(ui),[]);
});

test('overview keeps cumulative goal events distinct from the period and unknown spend', async t => {
  const data = acquisitionFixture();
  Object.assign(data.performance.periods['7'], {spend_state:'UNAVAILABLE', spent_usd:0});
  const ui = await open('/workspace', {fixture:data, respond(call) {
    if (call.url === rcUrl) return {...rcInitial, asset_type:'bot', event_type:'ACTIVATED', status:'receiving',
      product_destination:{kind:'bot',address:'t.me/example_bot'}, bot_url:'https://t.me/example_bot', live_count:32};
  }}); t.after(ui.close);
  const {d} = ui;
  const summary = d.querySelector('.growth-summary');
  assert.equal(summary.firstElementChild.id, 'growth-measurement-summary');
  assert.equal(summary.querySelector('strong').textContent, 'No data');
  assert.match(summary.textContent, /First activation.*Source sending events/);
  assert.doesNotMatch(summary.textContent, /no recorded events|32/);
  assert.equal(d.getElementById('growth-customers').textContent, '12');
  assert.equal(d.getElementById('growth-spend').textContent, '—');
  assert.equal(d.querySelector('.growth-budget').classList.contains('wallet-duplicate'), true);
  openResults(ui); await flush();
  assert.equal(d.getElementById('rc-period-context').hidden, false);
  assert.equal(d.getElementById('results-connection').previousElementSibling.className, 'v5-results-chart');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('a live connection alone cannot confirm the selected goal or populate the period', async t => {
  const ui = await open('/workspace', {fixture:acquisitionFixture(), respond(call) {
    if (call.url === rcUrl) return {...rcInitial, asset_type:'website', event_type:'SIGNUP', status:'receiving',
      product_destination:{kind:'website',address:'example.test'}, live_count:0};
  }}); t.after(ui.close);
  const summary = ui.d.querySelector('.growth-summary');
  assert.match(summary.textContent, /Sign-up.*Source sending events/);
  assert.doesNotMatch(summary.textContent, /Goal events received/);
  assert.equal(summary.querySelector('strong').textContent, 'No data');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('consecutive identical checks collapse without losing times or exposing internal reasons', async t => {
  const data = acquisitionFixture();
  data.autopilot.recent_decisions = ['internal-A','internal-A','internal-B','internal-A'].map((reason, i) => ({
    kind:'LAUNCH', outcome:'BLOCKED', reasons:[reason], recorded_at:`2026-11-26T16:0${4-i}:00Z`,
  }));
  const ui = await open('/workspace', {fixture:data}); t.after(ui.close);
  const panel = ui.d.getElementById('activity-timeline');
  const checks = [...panel.querySelectorAll('li')].filter(li => li.textContent.includes('Launch decision recorded'));
  assert.equal(checks.length, 3);
  const group = checks[0].querySelector('details');
  assert.equal(group.open, false);
  assert.match(group.querySelector('summary').textContent, /2 total/);
  group.open = true;
  assert.deepEqual([...checks[0].querySelectorAll('time')].map(el => el.dateTime),
    ['2026-11-26T16:04:00.000Z', '2026-11-26T16:03:00.000Z']);
  assert.doesNotMatch(panel.textContent, /internal-/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('an empty overview week has a compact publication state and a read-only month shortcut', async t => {
  const data = acquisitionFixture();
  const week = data.performance.periods['7'];
  week.publication_count = 0;
  week.publications = [];
  week.acquisition = {...week.acquisition, count:0, publication_count:0, community_count:0,
    daily:week.acquisition.daily.map(day => ({...day, count:0}))};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data}); t.after(ui.close);
  const hero = ui.d.getElementById('workspace-outcome-hero');
  const trend = ui.d.querySelector('[data-v3-publications-trend]');
  assert.equal(hero.hasAttribute('data-empty-publications'), true);
  assert.equal(trend.hidden, true);
  const month = ui.d.querySelector('#workspace-outcome-receipt [data-overview-month]');
  month.focus();
  month.click();
  assert.equal(ui.d.getElementById('growth-period-select').value, '30');
  assert.equal(ui.d.getElementById('results-period').value, '30');
  assert.equal(hero.hasAttribute('data-empty-publications'), false);
  assert.equal(trend.hidden, false);
  assert.equal(ui.d.activeElement, ui.d.getElementById('workspace-outcome-heading'));
  assert.match(ui.w.location.hash, /overview\?period=30$/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('overview reuses channel statuses and shows a reached limit separately from funds in the wallet', async t => {
  const data = acquisitionFixture();
  data.autopilot.autopilot_status = 'ACTIVE';
  Object.assign(data.autopilot.growth_balance, {
    available_usd:61.6, launch_limit_usd:38.4, launch_limit_remaining_usd:0, spendable_usd:0,
  });
  const telegram = {...activityChannels()[0], execution_ready:true};
  const meta = {...channels[0], platform:'INSTAGRAM', label:'Instagram & Facebook', mode:'RESEARCH_ONLY',
    publisher_mode:'PARTIZAN_MANAGED', meta_account_mode:'PARTIZAN_MANAGED', meta_ad_preview_available:true};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/channels')) return [telegram, meta];
    if (call.url.endsWith('/telegram/connection')) return {status:'ACTIVE', username:'demo_account'};
    if (call.url.endsWith('/telegram/automation')) return {status:'ENABLED', readiness_ok:true, review_policy:'REQUIRE_APPROVAL'};
  }}); t.after(ui.close);
  for (const [platform, expected] of [['TELEGRAM','Draft preparation enabled'],['INSTAGRAM','Preview available']]) {
    const mini = ui.d.querySelector(`#growth-channels [data-v3-manage="${platform}"] small`);
    const full = ui.d.querySelector(`#channel-snapshot [data-platform="${platform}"] .channel-live-status`);
    assert.equal(mini.textContent, expected);
    assert.equal(mini.textContent, full.textContent);
  }
  assert.equal(ui.d.getElementById('growth-budget-title').textContent, 'Available to use now');
  assert.equal(ui.d.getElementById('growth-budget-value').textContent, '$0.00');
  assert.match(ui.d.getElementById('growth-balance-note').textContent, /\$61\.60 in the wallet/);
  const notice = ui.d.getElementById('workspace-owner-action');
  assert.equal(notice.hidden, false);
  assert.equal(notice.previousElementSibling.id, 'workspace-outcome-hero');
  assert.match(notice.textContent, /Launch spending limit reached/);
  notice.querySelector('button').click();
  assert.equal(ui.d.getElementById('workspace-spending-limit').open, true);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('Activity opens search by default and the scheduled heading includes the Moscow calendar date and zone', async t => {
  const data = acquisitionFixture(); data.autopilot.autopilot_status = 'ACTIVE';
  const value = {...activityExample(), as_of:'2026-12-11T20:30:00Z', next_at:'2026-12-11T22:00:00Z'};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/telegram-discovery')) return {activity:value, stages:[]};
    if (call.url.endsWith('/channels')) return activityChannels();
  }}); t.after(ui.close);
  const nav = ui.d.querySelector('#design-results-nav');
  assert.match(ui.d.getElementById('growth-run-title').textContent, /12 Dec.*01:00 MSK/);
  ui.d.querySelector('[data-workspace-section="activity"]').click();
  await flush();
  assert.equal(nav.querySelector('[data-design-result="progress"]').getAttribute('aria-current'), 'page');
  assert.equal(nav.querySelector('[data-design-result="history"]').textContent, 'Publication history');
  nav.querySelector('[data-design-result="history"]').click();
  await flush();
  assert.equal(nav.querySelector('[data-design-result="history"]').getAttribute('aria-current'), 'page');
  assert.match(ui.w.location.hash, /activity\/history\?/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});


test('Results pairs a current Meta draft and product with the saved goal and clears the conflict after explicit correction', async t => {
  const data = acquisitionFixture();
  data.project.product_link = 'https://t.me/ExampleProductBot';
  const product = {kind:'bot',address:'t.me/exampleproductbot'};
  let connection = {
    ...rcInitial, product_destination:product, meta_draft_destination:{kind:'invite',address:null},
    asset_type:'website', event_type:'SIGNUP', status:'verified',
    verified_at:'2026-03-16T10:01:00Z', last_live_at:null, live_count:0,
  };
  const ui = await open('/workspace', {fixture:data, respond(call) {
    if (call.url !== rcUrl) return;
    if (call.method === 'PUT') connection = {...connection,...call.body, meta_draft_destination:null, meta_draft_requires_review:true,
      status:'awaiting_test', verified_at:null};
    return connection;
  }}); t.after(ui.close);
  const el = id => ui.d.getElementById(id);
  assert.equal(el('workspace-goal-warning').hidden, false);
  assert.match(el('workspace-goal-warning').textContent, /product link opens Telegram/);
  const status = el('workspace-outcome-hero').querySelector('#overview-goal-status');
  assert.match(status.textContent, /Website · Sign-up.*product link opens Telegram/);
  status.nextElementSibling.click(); await flush();
  assert.equal(el('results-connection').open, true);
  assert.equal(ui.d.activeElement, el('results-connection').querySelector('summary'));
  assert.deepEqual(mutations(ui), []);
  ui.d.querySelector('[data-workspace-section="review"]').click(); await flush();
  el('workspace-goal-warning').querySelector('button').click(); await flush();
  assert.equal(el('results-connection').open, true);
  assert.equal(ui.calls.filter(call => call.url === rcUrl).length, 1);
  assert.equal(el('rc-summary-warning').hidden, false);
  el('results-connection').open = true; await flush();
  assert.equal(el('rc-product-link').textContent, product.address);
  assert.match(el('rc-meta-link').textContent, /Telegram invite link/);
  assert.match(el('rc-saved-goal').textContent, /Website · Sign-up/);
  assert.match(el('rc-status').textContent, /Last test.*No live server event/s);
  assert.match(el('rc-mismatch').textContent, /Meta draft leads to Telegram/);
  el('rc-review-goal').click();
  assert.equal(ui.d.activeElement, el('rc-asset'));
  assert.equal(el('rc-asset').value, 'website');
  const language = el('partizan-ui-language');
  language.value = 'ru'; language.dispatchEvent(new ui.w.Event('change', {bubbles:true})); await flush();
  assert.match(el('rc-summary-warning').textContent, /Сверьте назначение/);
  assert.match(el('rc-saved-goal').textContent, /Сайт · Регистрация/);
  el('rc-asset').value = 'bot';
  el('rc-asset').dispatchEvent(new ui.w.Event('change'));
  assert.deepEqual(mutations(ui), []);
  submit(ui, 'rc-form'); await flush();
  assert.deepEqual(mutations(ui).map(call => [call.method, call.body]), [['PUT',{
    asset_type:'bot', event_type:'BOT_START', bot_url:'https://t.me/exampleproductbot',
  }]]);
  assert.equal(el('rc-meta-draft').hidden, false);
  assert.match(el('rc-meta-link').textContent, /Нужно обновить черновик/);
  assert.equal(el('rc-open-meta').hasAttribute('data-meta-ad-preview'), false);
  assert.equal(el('rc-summary-warning').hidden, true);
  assert.equal(el('workspace-goal-warning').hidden, true);
  assert.match(el('rc-saved-goal').textContent, /Telegram-бот · Запуск бота/);
  assert.doesNotMatch(el('rc-status').textContent, /Последний тест/);
  assert.deepEqual(ui.errors, []);
});

test('overview leads with the period and keeps a reached limit alongside reviewable drafts', async t => {
  const data = acquisitionFixture(); data.autopilot.autopilot_status = 'ACTIVE';
  Object.assign(data.autopilot.growth_balance, {launch_limit_usd:10, launch_limit_remaining_usd:0, spendable_usd:0});
  const waiting = {action_id:'waiting', action_status:'PREPARED', platform:'TELEGRAM', action_type:'STANDALONE_POST',
    review_queue_eligible:true, review_publish_allowed:false, opportunity_title:'Waiting community'};
  const ready = {...waiting, action_id:'ready', action_type:'COMMENT', review_publish_allowed:true,
    opportunity_title:'Ready community'};
  let actions = [waiting];
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/community-actions')) return actions;
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/telegram-discovery')) return {activity:activityExample('ACTION_REQUIRED'), stages:[]};
  }}); t.after(ui.close);
  const review = ui.d.getElementById('workspace-next-review');
  const hero = ui.d.getElementById('workspace-outcome-hero');
  assert.equal(review.hidden, false);
  const notice = ui.d.getElementById('workspace-owner-action');
  assert.equal(review.previousElementSibling, notice);
  assert.equal(notice.previousElementSibling, hero);
  assert.equal(notice.hidden, false);
  actions = [waiting, ready];
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:community-actions-rendered', {
    detail:{projectId:'project-1', state:'ready', actions},
  }));
  await flush();
  assert.match(ui.d.getElementById('growth-run-title').textContent, /Reconnect Telegram/);
  assert.equal(hero.nextElementSibling, notice);
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /Launch spending limit reached/);
  assert.match(review.textContent, /Ready for review · 1.*Waiting · 1/);
  assert.equal(ui.d.querySelector('.growth-budget').classList.contains('wallet-duplicate'), false);
  assert.match(review.textContent, /Ready community/);
  assert.doesNotMatch(review.textContent, /Waiting community/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('overview opens only current project clarifications and reuses the saved form without posting', async t => {
  const data = acquisitionFixture(); data.autopilot.autopilot_status = 'ACTIVE';
  const draft = {status:'PENDING', scan_id:'saved-scan', can_confirm:true, proposed:{name:'Saved product', description:'Saved clarification'}};
  const evidence = {pending:draft, pending_review_current:false};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/product')) return evidence;
  }}); t.after(ui.close);
  const notice = ui.d.getElementById('workspace-owner-action');
  assert.equal(notice.hidden, true);
  const notify = projectId => ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:product-evidence-ready', {
    detail:{projectId, data:{...evidence, pending_review_current:true}},
  }));
  notify('different-project');
  assert.equal(notice.hidden, true);
  notify('project-1');
  assert.match(notice.textContent, /Product clarification ready for review/);
  assert.equal(notice.hidden, false);
  const readCount = ui.calls.filter(call => call.method === 'GET' && call.url.endsWith('/product')).length;
  notice.querySelector('button').click();
  await flush();
  assert.equal(ui.d.getElementById('product-rescan-form').classList.contains('hidden'), false);
  assert.equal(ui.d.getElementById('product-rescan-scan-id').value, draft.scan_id);
  assert.equal(ui.d.getElementById('product-rescan-name').value, draft.proposed.name);
  assert.equal(ui.calls.filter(call => call.method === 'GET' && call.url.endsWith('/product')).length, readCount);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('V5 illustrative report changes period and day without contacting campaign APIs', async t => {
  const ui = await open('/');
  t.after(ui.close);
  const {d, w} = ui;
  const calls = ui.calls.length;
  assert.equal(d.getElementById('sample-total').textContent, '48');
  d.querySelector('[data-sample-days="30"]').click();
  assert.equal(d.getElementById('sample-total').textContent, '155');
  assert.equal(d.getElementById('sample-cost').textContent, '$62.00');
  const range = d.querySelector('.sample-graph input');
  range.value = '0';
  range.dispatchEvent(new w.Event('input', {bubbles:true}));
  assert.equal(range.getAttribute('aria-valuetext'), 'Nov 13 · 1 start');
  assert.equal(ui.calls.length, calls);
  assert.deepEqual(ui.errors, []);
});

test('V5 overview trend follows the project measure and report period without writes', async t => {
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture('BOT_START')});
  t.after(ui.close);
  const {d, w} = ui;
  const plot = d.getElementById('growth-daily');
  const range = plot.querySelector('input');
  assert.equal(range.max, '6');
  assert.match(range.getAttribute('aria-valuetext'), /3 bot starts/);
  range.value = '0';
  range.dispatchEvent(new w.Event('input', {bubbles:true}));
  assert.match(plot.querySelector('strong').textContent, /0 bot starts/);
  const period = d.getElementById('growth-period-select');
  period.value = '30';
  period.dispatchEvent(new w.Event('change', {bubbles:true}));
  await flush();
  assert.equal(plot.querySelector('input').max, '29');
  assert.equal(d.getElementById('growth-customers').textContent, '3');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('explicit landing brief survives the handoff without opening a prior project or putting its text in the URL', async t => {
  const landing = await open('/'); t.after(landing.close);
  const field = landing.d.getElementById('hero-product-link');
  const fallback = landing.d.getElementById('hero-describe-link');
  assert.equal(fallback.hidden, false);
  field.value = 'https://example.test/product';
  landing.d.querySelector('[data-product-mode="describe"]').click();
  assert.equal(field.disabled, true);
  assert.equal(fallback.hidden, true);
  const brief = 'A description with a private test phrase for the next step.';
  const textarea = landing.d.getElementById('hero-product-description');
  textarea.value = brief;
  landing.d.querySelector('[data-product-mode="link"]').click();
  assert.equal(field.value, 'https://example.test/product');
  assert.equal(fallback.hidden, false);
  landing.d.querySelector('[data-product-mode="describe"]').click();
  assert.equal(textarea.value, brief);
  submit(landing, 'hero-scan-form');
  const key = Object.keys(landing.w.sessionStorage).find(k => k.startsWith('partizan-brief-'));
  assert.ok(key);
  const ui = await open('/start', {
    query:'?mode=describe&draft=' + key.slice('partizan-brief-'.length),
    beforeScripts(w) {
      w.localStorage.setItem('partizan.customer.project','previous');
      w.localStorage.setItem('partizan.customer.token.previous','fixture');
      w.sessionStorage.setItem(key, landing.w.sessionStorage.getItem(key));
    }
  }); t.after(ui.close);
  assert.equal(ui.d.getElementById('brief').value, brief);
  assert.equal(ui.w.sessionStorage.getItem(key),null);
  assert.equal(ui.w.location.search,'?mode=describe');
  assert.equal(ui.w.localStorage.getItem('partizan.customer.project'),'previous');
  assert.equal(ui.calls.some(c => c.url.includes('/previous')),false);
  assert.deepEqual(mutations(ui),[]);
  assert.deepEqual(ui.errors,[]);
});

test('V5 history follows the report period, UTC midnight and confirmed status without losing the full archive', async t => {
  const stamp = '2026-11-26T21:49:00Z';
  const action = {action_id:'late', platform:'TELEGRAM', action_type:'COMMENT', action_status:'EXECUTED',
    content_text:'Original message', execution_at:stamp};
  const actions = [action, {...action,action_id:'older',execution_at:'2026-11-11T00:00:00Z'},
    {...action,action_id:'draft',action_status:'PREPARED',prepared_at:stamp}];
  const ui = await open('/workspace', {fixture:acquisitionFixture(),respond:call =>
    call.url.endsWith('/community-actions') ? actions : undefined}); t.after(ui.close);
  const {d,w}=ui;
  d.querySelector('[data-workspace-section=activity]').click();
  d.querySelector('#design-results-nav [data-design-result=history]').click(); await flush();
  const shown = () => [...d.querySelectorAll('.community-action-card:not([hidden])')].map(n => n.dataset.actionId);
  assert.deepEqual(shown(),['late']);
  assert.match(d.querySelector('[data-action-id=late]').textContent,/26 Nov 2026.*21:49 UTC/);
  d.querySelector('.v5-report-period [data-report-period="30"]').click(); await flush();
  assert.deepEqual(shown(),['late','older']);
  assert.equal(d.getElementById('results-period').value,'30');
  assert.equal(d.querySelector('[data-history-filter=days]').value,'30');
  const lang = d.getElementById('partizan-ui-language');
  lang.value='ru'; lang.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(d.querySelector('[data-action-id=late]').textContent,/26 нояб.*21:49 UTC/);
  assert.match(d.querySelector('[data-history-filter=status]').textContent,/Все статусы/);
  const status = d.querySelector('[data-history-filter=status]');
  status.value='ALL'; status.dispatchEvent(new w.Event('change',{bubbles:true}));
  assert.equal(shown().length,3);
  assert.deepEqual(mutations(ui),[]);
  assert.deepEqual(ui.errors,[]);
});


for (const mobile of [false, true]) {
  test(`V5 ${mobile ? 'mobile More' : 'desktop sidebar'} section navigation resets scroll without replaying a reset on route restoration`, async t => {
    const resets = [];
    let scroll = 0;
    const ui = await open('/workspace', {
      query: '?project=project-1', fixture: acquisitionFixture(),
      beforeScripts(w) {
        w.matchMedia = query => ({ matches: mobile && query === '(max-width:760px)', addEventListener() {}, removeEventListener() {} });
        w.scrollTo = options => { resets.push({...options, hash:w.location.hash}); scroll = options.top; };
      },
    }); t.after(ui.close);
    const { d, w } = ui, nav = d.getElementById('workspace-navigation');
    const controls = [
      ['[data-tab=channels]', 'Channels'], ['[data-workspace-section=strategy]', 'Strategy'],
      ['[data-tab=overview]', 'Overview'], ['[data-workspace-section=review]', 'Review queue'],
      ['[data-tab=activity]', 'Results'], ['[data-workspace-section=activity]', 'Activity'],
      ['#workspace-project-entry', project.name], ['[data-tab=settings]', 'Project settings'],
    ];
    for (const [selector, heading] of controls) {
      const button = nav.querySelector(selector);
      if (mobile && button.closest('#workspace-more-panel')) {
        nav.querySelector('.task-more').click();
        assert.equal(nav.classList.contains('task-menu-open'), true);
      }
      resets.length = 0; scroll = 203;
      button.click(); await flush();
      assert.equal(scroll, 0, `${selector} returns to page start`);
      assert.equal(resets.length, 1, `${selector} scrolls once, not on hash replay`);
      assert.equal(resets[0].behavior, 'instant');
      assert.equal(resets[0].hash, w.location.hash, 'route is recorded before resetting scroll');
      assert.equal(d.getElementById('design-page-title').textContent, heading);
      assert.equal(nav.classList.contains('task-menu-open'), false);
    }
    scroll = 427; resets.length = 0;
    w.history.back(); await flush(); await flush();
    assert.equal(d.getElementById('design-page-title').textContent, project.name);
    assert.equal(scroll, 427, 'history restoration is not overridden by the route replay');
    assert.equal(resets.length, 0);
    w.history.forward(); await flush(); await flush();
    assert.equal(d.getElementById('design-page-title').textContent, 'Project settings');
    assert.equal(resets.length, 0);
    w.dispatchEvent(new w.CustomEvent('partizan:workspace-snapshot', { detail: { projectId:'project-1', data:acquisitionFixture() } }));
    await flush();
    assert.equal(resets.length, 0, 'refreshing the same route does not interrupt current scroll');
    assert.equal(mutations(ui).length, 0);
    assert.deepEqual(ui.errors, []);
  });
}

test('Activity progress columns keep independent native groups and route visibility after a snapshot', async t => {
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture()}); t.after(ui.close);
  const {d, w} = ui;
  const activity = d.querySelector('[data-tab-panel="activity"]');
  const main = activity.querySelector(':scope > .v5-activity-main');
  const side = activity.querySelector(':scope > .v5-activity-side');
  assert.ok(main && side);
  assert.equal(main.firstElementChild.id, 'activity-timeline');
  assert.ok(main.contains(d.getElementById('performance-overview')));
  assert.ok(main.contains(d.querySelector('.v3-progress-archive')));
  assert.ok(main.querySelector('.v5-activity-archive'));
  assert.equal(side.firstElementChild.id, 'telegram-discovery-panel');
  assert.equal(side.children.length, 1);
  d.querySelector('[data-workspace-section=activity]').click(); await flush();
  assert.equal(main.hasAttribute('data-design-hidden'), false);
  assert.equal(side.hasAttribute('data-design-hidden'), false);
  assert.equal(d.getElementById('activity-timeline').hasAttribute('data-design-hidden'), false);
  d.querySelector('[data-design-result=history]').click(); await flush();
  assert.equal(main.hasAttribute('data-design-hidden'), true);
  assert.equal(side.hasAttribute('data-design-hidden'), true);
  assert.equal(d.getElementById('community-action-inbox').hasAttribute('data-design-hidden'), false);
  w.dispatchEvent(new w.CustomEvent('partizan:workspace-snapshot', {detail:{projectId:'project-1', data:acquisitionFixture()}}));
  await flush();
  assert.equal(activity.querySelectorAll(':scope > .v5-activity-main').length, 1);
  assert.equal(activity.querySelectorAll(':scope > .v5-activity-side').length, 1);
  assert.equal(main.firstElementChild.id, 'activity-timeline');
  assert.equal(side.firstElementChild.id, 'telegram-discovery-panel');
  assert.equal(main.hasAttribute('data-design-hidden'), true);
  assert.equal(side.hasAttribute('data-design-hidden'), true);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});


test('V5 focused Meta settings show only the chosen channel and keep saved preview and placement separate', async t => {
  const meta = {...channels[0], platform:'INSTAGRAM', label:'Instagram & Facebook',
    mode:'RESEARCH_ONLY', publisher_mode:'PARTIZAN_MANAGED', meta_account_mode:'PARTIZAN_MANAGED',
    meta_ad_preview_enabled:true, meta_ad_preview_available:true, meta_payment_setup_ready:false,
    execution_ready:false, meta_delivery:{placement:'BOTH'}};
  const preview = {project_id:'project-1', version:'saved-v5-meta', placement:'BOTH',
    primary_text:'Source text', headline:'Saved ad', cta_type:'LEARN_MORE',
    destination_url:'https://example.test/product', image_url:'/v1/public/creative-blobs/test'};
  const ui = await open('/workspace', {query:'?project=project-1', respond(call) {
    if (call.url.endsWith('/channels')) {
      if (call.method === 'PUT') meta.meta_delivery.placement = call.body.channels[0].meta_placement;
      return [...channels, meta];
    }
    if (call.url.endsWith('/meta/ad-preview')) return preview;
  }}); t.after(ui.close);
  const d = ui.d;
  d.querySelector('.ws-nav [data-tab="channels"]').click();
  d.querySelector('#channel-snapshot [data-design-manage="INSTAGRAM"]').click();
  await flush(); await flush();
  const panel = () => d.querySelector('.channel-manage-meta');
  const tab = d.querySelector('[data-tab-panel=channels]');
  assert.ok(tab.classList.contains('is-managing-meta'));
  assert.equal(d.querySelectorAll('#channels-table-body > tr:not([hidden])').length, 1);
  assert.equal(d.activeElement, d.getElementById('channel-manage-title'));
  assert.equal(panel().querySelector('[data-meta-placement]').value, 'BOTH');
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new ui.w.Event('change', {bubbles:true})); await flush();
  assert.equal(panel().querySelector('[data-meta-placement] option:checked').textContent, 'Facebook и Instagram');
  picker.value = 'en'; picker.dispatchEvent(new ui.w.Event('change', {bubbles:true})); await flush();
  assert.equal(panel().querySelector('[data-meta-placement] option:checked').textContent, 'Facebook and Instagram');
  assert.match(panel().textContent, /Project is paused/);
  assert.match(panel().textContent, /Setup pending/);
  assert.equal(panel().querySelector('.channel-manage-meta-advanced').open, false);
  assert.equal(panel().querySelector('[data-connect-channel="INSTAGRAM"]'), null);
  assert.equal(panel().querySelector('.channel-publisher-select'), null);
  assert.deepEqual(mutations(ui), []);
  panel().querySelector('[data-meta-ad-preview=view]').click(); await flush();
  const dialog = d.getElementById('meta-ad-preview');
  assert.equal(dialog.open, true);
  dialog.querySelector('[data-preview-feed=FACEBOOK]').click();
  assert.equal(dialog.querySelector('[data-preview-field=headline]').textContent, 'Saved ad');
  assert.match(dialog.querySelector('[data-preview-detail=placement]').textContent, /Facebook.*Instagram/);
  assert.deepEqual(mutations(ui), []);
  dialog.querySelector('[data-preview-close]').click();
  panel().querySelector('[data-meta-manage-back]').click();
  assert.equal(tab.classList.contains('is-managing-meta'), false);
  assert.equal(d.getElementById('design-channel-details').open, false);
  assert.equal(d.activeElement, d.querySelector('#channel-snapshot [data-design-manage=INSTAGRAM]'));
  assert.deepEqual(mutations(ui), []);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:manage-channel', {detail:{platform:'INSTAGRAM', focus:'placements'}}));
  await flush(); await flush();
  const placement = panel().querySelector('[data-meta-placement]');
  assert.equal(d.activeElement, placement);
  placement.value = 'FACEBOOK';
  placement.dispatchEvent(new ui.w.Event('change', {bubbles:true})); await flush(); await flush();
  assert.deepEqual(mutations(ui).map(c=>[c.method,c.url,c.body]), [
    ['PUT','/customer/workspace/project-1/channels',{channels:[{platform:'INSTAGRAM',meta_placement:'FACEBOOK'}]}],
  ]);
  assert.equal(panel().querySelector('[data-meta-placement]').value, 'FACEBOOK');
  assert.deepEqual(ui.errors, []);
});

test('V5 history uses real saved community names before generic saved-action labels', async t => {
  const data = acquisitionFixture();
  data.performance.periods['30'].publications = [{action_id:'exact-action', platform:'TELEGRAM',
    title:'A real recorded community', target_url:'https://t.me/example/201', published_at:'2026-12-10T12:03:00Z'}];
  const action = {action_id:'exact-action', platform:'TELEGRAM', action_type:'COMMENT', action_status:'EXECUTED',
    review_destination_title:'Telegram saved action', opportunity_title:'Telegram saved action',
    target_url:'https://t.me/example/201', content_text:'Exact publication text', execution_at:'2026-12-10T12:03:00Z'};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/community-actions')) return [action, {...action, action_id:'fallback', target_url:'https://t.me/public_group/202'}];
    if (call.url.endsWith('/channels')) return manageChannels();
  }}); t.after(ui.close);
  assert.equal(ui.d.querySelector('[data-action-id=exact-action] .community-action-heading strong').textContent, 'A real recorded community');
  assert.equal(ui.d.querySelector('[data-action-id=fallback] .community-action-heading strong').textContent, '@public_group');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});


test('V5 RU product evidence and voice localize only interface labels and return to EN', async t => {
  const history = {
    original_submission_available:true, original_submission:{description:'Overview',recorded_at:'2026-11-26T21:49:00Z',product_link:'https://example.test/product'},
    earliest_saved_input:'Product', versions:[
      {revision_id:'ref-1',confirmed_at:'2026-11-26T21:49:00Z',facts:{description:'Results'}},
      {revision_id:'ref-2',confirmed_at:'2026-12-01T01:00:00Z',reason:'Settings',facts:{description:'Review draft'}}
    ]
  };
  const voice = {status:'REVIEW_REQUIRED', active_version_id:'v1',versions:[{
    version:1, version_id:'v1',status:'PREVIOUS_VOICE_REVIEW_REQUIRED',generator_prompt_version:'saved-voice-v1',
    source_matches_current_product:true, character:{
      character_summary:'Character',default_tone:'Default tone',speech_traits:['Review draft'],adaptation_rules:['Results'],
      style_instruction:'Complete style instruction',derivation_summary:'Overview',fact_refs:['description'],
      examples:[{surface:'Informal discussion',context:'Original context',message:'Review draft',origin:'SYNTHETIC_UNVERIFIED'}]
    }
  }]};
  const ui = await open('/workspace', {query:'?project=project-1',fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/product') ? {product:{name:'Product',description:'Results'},history,voice} : undefined});
  t.after(ui.close);
  const {d,w}=ui;
  const switchTo = async language => {
    const picker=d.getElementById('partizan-ui-language');
    picker.value=language; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  };
  const sources = d.querySelector('.project-evidence-sources'), snapshots = d.querySelector('.project-evidence-history');
  const panel = d.querySelector('.product-voice-panel');
  assert.equal(panel.tagName,'DETAILS'); assert.equal(panel.open,false);
  await switchTo('ru');
  assert.match(sources.textContent,/Сохранено · 26 нояб\..*21:49 UTC/);
  assert.equal(sources.querySelector('p[data-i18n-ignore]').textContent,'Overview');
  assert.match(snapshots.textContent,/Сохранённая версия 1 · 26 нояб\..*21:49 UTC/);
  assert.match(snapshots.textContent,/До: Results/);
  assert.match(snapshots.textContent,/После: Review draft/);
  assert.match(snapshots.textContent,/Причина: Settings/);
  assert.match(panel.textContent,/Версия 1 · Предыдущая версия, нужна проверка/);
  assert.equal(panel.querySelector('.product-voice-detail b').textContent,'Характер');
  assert.equal(panel.querySelector('.product-voice-detail p').textContent,'Character');
  assert.match(panel.textContent,/Синтетический пример 1 · Неформальное обсуждение \(не опубликованное сообщение\)/);
  assert.match(panel.textContent,/ID версии: v1 · saved-voice-v1 · Источник продукта актуален/);
  panel.open=true;
  await switchTo('en');
  assert.equal(panel.open,true,'language changes preserve disclosure selection');
  assert.match(sources.textContent,/Preserved · 26 Nov.*21:49 UTC/);
  assert.match(snapshots.textContent,/Before: Results/);
  assert.match(panel.textContent,/Version 1 · Previous, needs review/);
  assert.deepEqual(mutations(ui),[]);
  assert.deepEqual(ui.errors,[]);
});

test('V5 RU product empty states and Strategy test evidence guard are localized for preference at boot', async t => {
  const data=acquisitionFixture();
  data.project.research_state='READY';
  const ui=await open('/workspace',{query:'?project=project-1',fixture:data,
    beforeScripts:w=>w.localStorage.setItem('partizan-workspace-ui-language','ru'),
    respond:call=>{
      if(call.url.endsWith('/product'))return {product:{name:'Product',description:'Promoted asset: original description'},history:{versions:[]},pending:{status:'PENDING'}};
      if(call.url.endsWith('/autoresearch'))return {status:'NO_BASELINE',configured:false,remaining_research_budget:null,provenance:[],recent_trials:[],recent_evaluations:[]};
    }});
  t.after(ui.close);
  const {d,w}=ui;
  assert.match(d.querySelector('.project-evidence-sources').textContent,/Первоначальное описание отдельно не сохранялось/);
  assert.match(d.querySelector('.project-evidence-history').textContent,/Сохранённых версий пока нет/);
  assert.match(d.querySelector('#product-rescan-status').textContent,/Готовое уточнение ждёт проверки/);
  assert.match(d.querySelector('#product-card-summary .product-impact-status').textContent,/В старом описании остались технические сведения/);
  d.getElementById('autoresearch-tab').click();await flush();
  assert.match(d.getElementById('autoresearch-winner-metrics').textContent,/Чтобы определить лучший вариант/);
  assert.match(d.getElementById('autoresearch-testing-meta').textContent,/Бюджет на исследование ограничен/);
  assert.match(d.getElementById('autoresearch-boundary').textContent,/Источники исследования помогают обосновать выбор теста/);
  const picker=d.getElementById('partizan-ui-language');
  picker.value='en';picker.dispatchEvent(new w.Event('change',{bubbles:true}));await flush();
  assert.equal(d.getElementById('autoresearch-winner-metrics').textContent,'Partizan will not invent a winner from public research.');
  assert.deepEqual(mutations(ui),[]);assert.deepEqual(ui.errors,[]);
});


// Layout topology is asserted here; viewport geometry is covered by browser acceptance.
test('V5 settings group keeps native project controls and owner actions, with saved voice collapsed', async t => {
  const ui = await open('/workspace', {
    query:'?project=project-1#/settings?period=7',
    fixture:acquisitionFixture(),
  });
  t.after(ui.close);
  const {d}=ui;
  assert.equal(d.getElementById('workspace').dataset.page, 'settings');
  const projectGroup=d.querySelector('.settings-grid.v5-settings-group');
  assert.ok(projectGroup.querySelector('#fund-form'));
  assert.ok(projectGroup.querySelector('#guardrail-form'));
  assert.ok(projectGroup.querySelector('#meta-options-form'));
  assert.ok(projectGroup.querySelector('#settings-shortcuts [data-v3-balance]'));
  const ownerGroup=d.getElementById('settings-owner-actions');
  const product=d.getElementById('project-details-card');
  assert.equal(ownerGroup.parentElement, product);
  assert.ok(ownerGroup.querySelector('#settings-llm'));
  assert.equal(ownerGroup.querySelector('a').getAttribute('href'), '/contact');
  const voice=product.querySelector('details.product-voice-panel');
  assert.ok(voice);
  assert.equal(voice.open, false);
  assert.ok(voice.querySelector('summary #product-voice-status'));
  assert.ok(voice.querySelector('#product-voice-versions'));
  voice.open=true;
  assert.equal(voice.open,true);
  assert.ok(product.querySelector('#delete-project-button'));
  assert.ok(product.querySelector('#product-rescan-form'));
  d.getElementById('workspace-project-entry').click(); await flush();
  assert.equal(d.getElementById('workspace').dataset.page, 'project');
  assert.equal(projectGroup.hasAttribute('data-project-hidden'), true);
  assert.equal(product.hasAttribute('data-project-hidden'), false);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

test('V5 result chart groups existing interactive controls under one heading and keeps summaries separate', async t => {
  const ui=await open('/workspace',{query:'?project=project-1#/results?period=7',fixture:acquisitionFixture()});
  t.after(ui.close);
  const {d}=ui;
  const chart=d.querySelector('.v5-results-chart');
  const results=d.getElementById('results-performance');
  assert.equal(chart.parentElement,results);
  assert.equal(chart.getAttribute('aria-labelledby'),'results-chart-title');
  for (const id of ['results-chart-title','results-chart-bars','results-day-selection','results-chart-note','results-chart-spend']) {
    assert.ok(chart.contains(d.getElementById(id)), id + ' must be in the chart');
  }
  assert.equal(d.getElementById('results-acquisition-summary').parentElement,results);
  assert.equal(d.getElementById('results-connection').parentElement,results);
  assert.equal(d.getElementById('results-llm-costs').parentElement,results);
  d.getElementById('results-chart-spend').click();
  assert.equal(d.getElementById('results-chart-spend').getAttribute('aria-pressed'),'true');
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});


test('V5 overview and Results period buttons share one read-only reporting period', async t => {
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture()});
  t.after(ui.close);
  const overview = ui.d.getElementById('growth-period-control');
  const month = overview.querySelector('[data-report-period="30"]');
  assert.equal(overview.hidden, false);
  assert.ok(month);
  month.click(); await flush();
  assert.equal(month.getAttribute('aria-pressed'), 'true');
  assert.equal(overview.querySelector('[data-report-period="7"]').getAttribute('aria-pressed'), 'false');
  assert.equal(ui.d.getElementById('growth-period-select').value, '30');
  assert.equal(ui.d.getElementById('results-period').value, '30');
  openResults(ui); await flush();
  const week = ui.d.querySelector('.v5-report-period [data-report-period="7"]');
  assert.equal(week.getAttribute('aria-pressed'), 'false');
  week.click(); await flush();
  assert.equal(overview.querySelector('[data-report-period="7"]').getAttribute('aria-pressed'), 'true');
  assert.equal(ui.d.getElementById('growth-period-select').value, '7');
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('V5 LLM shortcut reveals, focuses and scrolls the owner-only section after route replay', async t => {
  const data = {...acquisitionFixture(), llm_costs_available:true};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond:c=>c.url===llmCostUrl?llmCostReport():undefined});
  t.after(ui.close);
  const settings = ui.d.querySelector('.ws-nav [data-tab="settings"]');
  settings.click(); await flush();
  ui.d.getElementById('settings-llm').click(); await flush(); await flush();
  const card = ui.d.getElementById('results-llm-costs');
  const heading = card.querySelector('summary');
  assert.equal(card.open,true);
  assert.equal(card.hidden,false);
  assert.equal(heading.dataset.testScrolled,'true');
  assert.equal(ui.d.activeElement,heading);
  assert.match(ui.w.location.hash, /#\/results\?period=7$/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('V5 Activity combines dated retained events without counting failed/undated actions as publications', async t => {
  const data = acquisitionFixture();
  for (const p of Object.values(data.performance.periods)) {
    p.publications = p.publications.slice(0,1);
    p.publication_count = 1; p.acquisition.count = 1;
  }
  data.autopilot.recent_decisions = [
    {kind:'GROWTH_CONTROL',recorded_at:'2026-11-26T16:00:00Z',outcome:'CONTINUED',decision:'CONTINUE',reasons:[]},
    {kind:'GROWTH_CONTROL',outcome:'CONTINUED',decision:'CONTINUE',reasons:[]},
  ];
  const actions = [
    {action_id:'published-0',platform:'TELEGRAM',action_type:'COMMENT',action_status:'EXECUTED',execution_outcome:'EXECUTED',execution_at:'2026-11-26T12:00:00Z',prepared_at:'2026-11-22T09:00:00Z',opportunity_title:'Telegram saved action',target_url:'https://t.me/example/2148'},
    {action_id:'draft',platform:'TELEGRAM',action_type:'STANDALONE_POST',action_status:'PREPARED',prepared_at:'2026-11-25T10:00:00Z',review_access_checked_at:'2026-11-26T09:00:00Z',review_destination_title:'Saved draft community'},
    {action_id:'past',platform:'TELEGRAM',action_type:'COMMENT',action_status:'PREPARED',prepared_at:'2026-11-20T13:00:00Z',opportunity_title:'Older dated draft'},
    {action_id:'undated',platform:'TELEGRAM',action_type:'COMMENT',action_status:'PREPARED',prepared_at:'invalid',opportunity_title:'Undated draft'},
    {action_id:'failed',platform:'TELEGRAM',action_type:'COMMENT',action_status:'FAILED',execution_outcome:'FAILED',execution_at:'2026-11-26T11:00:00Z',opportunity_title:'Failed execution'},
    {action_id:'receipt-only',platform:'TELEGRAM',action_type:'COMMENT',action_status:'EXECUTED',execution_outcome:'EXECUTED',execution_at:'2026-11-26T11:00:00Z',opportunity_title:'Receipt creation is not publication'},
    {action_id:'future',platform:'TELEGRAM',action_type:'COMMENT',action_status:'PREPARED',prepared_at:'2026-11-27T21:00:00Z',opportunity_title:'Future draft'},
    ...Array.from({length:6},(_,i)=>({action_id:'additional-'+i,platform:'TELEGRAM',action_type:'COMMENT',action_status:'PREPARED',prepared_at:'2026-11-25T11:00:00Z',opportunity_title:'Extra draft '+i})),
  ];
  const ui = await open('/workspace',{query:'?project=project-1',fixture:data,respond:c=>c.url.endsWith('/community-actions')?actions:undefined});
  t.after(ui.close);
  const panel = ui.d.getElementById('activity-timeline');
  assert.equal(panel.querySelectorAll(':scope > ol li').length,8);
  const more = panel.querySelector(':scope > details');
  assert.equal(more.hidden,false);
  const all = [...panel.querySelectorAll('li')];
  assert.equal(all.filter(row=>row.querySelector('strong')?.textContent==='Published').length,1);
  assert.match(panel.textContent,/Draft prepared.*Saved draft community/s);
  assert.match(panel.textContent,/Access checked/);
  assert.match(panel.textContent,/Growth decision recorded/);
  assert.doesNotMatch(panel.textContent,/Undated draft|Failed execution|Older dated draft|Receipt creation is not publication|Future draft/);
  more.open=true;
  ui.d.querySelector('#growth-period-control [data-report-period="30"]').click(); await flush();
  assert.match(panel.textContent,/Older dated draft/);
  assert.equal(more.open,true);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('V5 LLM report uses Russian dates and generated labels without another request', async t => {
  const ui = await open('/workspace',{fixture:{...acquisitionFixture(),llm_costs_available:true},respond:c=>c.url===llmCostUrl?llmCostReport():undefined});
  t.after(ui.close);
  openResults(ui); await flush();
  const lang=ui.d.getElementById('partizan-ui-language');
  lang.value='ru'; lang.dispatchEvent(new ui.w.Event('change',{bubbles:true})); await flush();
  const content=ui.d.getElementById('results-llm-costs-content');
  assert.match(content.textContent,/Учтённых запросов: 5/);
  assert.match(content.textContent,/нояб/);
  assert.match(content.textContent,/Нет данных/);
  assert.match(content.textContent,/Подготовка черновиков/);
  assert.doesNotMatch(content.textContent,/recorded requests|\bNov\b|No data/);
  assert.equal(ui.calls.filter(call=>call.url===llmCostUrl).length,1);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('V5 failed focused channel reads cannot restore stale settings on language change', async t => {
  for (const platform of ['INSTAGRAM','TELEGRAM']) {
    const meta = {...channels[0], platform:'INSTAGRAM', label:'Instagram & Facebook',
      mode:'RESEARCH_ONLY', publisher_mode:'PARTIZAN_MANAGED', meta_account_mode:'PARTIZAN_MANAGED',
      meta_ad_preview_enabled:true, meta_ad_preview_available:true, meta_delivery:{placement:'BOTH'}};
    let fail = false;
    const ui = await open('/workspace', {query:'?project=project-1', respond:manageRespond([...manageChannels(),meta], call=>{
      if (fail && call.method === 'GET' && call.url.endsWith('/channels')) throw new Error('mock temporary channel read failure');
    })}); t.after(ui.close);
    const d = ui.d, body = d.getElementById('channels-table-body');
    d.querySelector('.ws-nav [data-tab=channels]').click();
    const openSettings = async () => {
      d.querySelector(`#channel-snapshot [data-design-manage=${platform}]`).click();
      await flush(); await flush();
    };
    const selector = platform === 'INSTAGRAM' ? '[data-meta-placement]' : '[name=telegram_mode]';
    const back = platform === 'INSTAGRAM' ? '[data-meta-manage-back]' : '[data-telegram-manage-back]';
    await openSettings();
    assert.ok(body.querySelector(selector));
    // Fail the current scoped refresh while retaining the last overview.
    fail = true;
    ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:manage-channel',{detail:{platform}}));
    await flush(); await flush();
    assert.equal(body.querySelector(selector), null);
    assert.ok(body.querySelector('[role=alert]'));
    assert.ok(body.querySelector(back));
    assert.ok(d.querySelector(`#channel-snapshot [data-design-manage=${platform}]`));
    const lang = d.getElementById('partizan-ui-language');
    for (const language of ['ru','en']) {
      lang.value = language; lang.dispatchEvent(new ui.w.Event('change',{bubbles:true}));
      await flush();
      assert.equal(body.querySelector(selector), null, 'language changes cannot restore stale editable settings');
      assert.ok(body.querySelector('[role=alert]'));
      assert.ok(body.querySelector(back));
    }
    body.querySelector(back).click();
    await flush();
    assert.equal(body.querySelector(selector), null);
    fail = false;
    await openSettings();
    assert.ok(body.querySelector(selector), 'a successful new read restores current controls');
    assert.deepEqual(mutations(ui), []);
    assert.deepEqual(ui.errors, []);
  }
});

test('resume shows the saved Telegram scopes and balance without modifying permissions', async t => {
  const data = structuredClone(fixture);
  data.autopilot.autopilot_status = 'PAUSED';
  data.autopilot.growth_balance.available_usd = 9.999;
  const grant = {...managePermission, review_policy:'REQUIRE_APPROVAL', max_publishes_per_day:2};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond:manageRespond(manageChannels(), call => {
    if (call.url.endsWith('/telegram/automation')) return grant;
  })}); t.after(ui.close);
  ui.d.getElementById('resume-button').click();
  const rows = ui.d.getElementById('resume-permissions');
  const facts = () => Object.fromEntries([...rows.querySelectorAll('dt')].map(dt => [dt.textContent, dt.nextElementSibling.textContent]));
  assert.equal(rows.hidden, false);
  assert.equal(facts().Sender, '@demo_profile');
  assert.match(facts().Messages, /approve each text/);
  assert.equal(facts()['Automatic joins'], 'Off');
  assert.equal(facts()['Publish limit per 24 hours'], '2');
  assert.match(facts()['Available balance'], /9.999/);
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:channel-launch-state', {detail:{
    projectId:'project-2',channel:{mode:'AUTO'},reviewPolicy:'AUTOMATIC',groupJoins:true,
  }}));
  assert.equal(facts()['Automatic joins'], 'Off');
  ui.d.querySelector('#workspace-status-confirmation [data-status-cancel]').click();
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

for (const status of ['ENABLED', 'PAUSED', 'REVOKED']) {
  test(`turning off automatic joins preserves the ${status} permission without reauthorizing execution`, async t => {
    const grant = {...managePermission, status, review_policy:'REQUIRE_APPROVAL', max_publishes_per_day:2, allow_community_joins:true};
    const ui = await open('/workspace', {query:'?project=project-1',respond:manageRespond(manageChannels(), call => {
      if (call.url.endsWith('/telegram/automation/joins')) {
        grant.allow_community_joins = false;
        return grant;
      }
      if (call.url.endsWith('/telegram/automation')) return grant;
    })}); t.after(ui.close);
    await enterTelegram(ui);
    const toggle = ui.d.querySelector('[data-telegram-joins-disable]');
    assert.equal(ui.d.querySelector('[name=confirm_client_owned_execution]').checked, false);
    toggle.click(); toggle.click(); await flush(); await flush();
    assert.deepEqual(mutations(ui).map(c => [c.method,c.url,Boolean(c.body)]), [
      ['DELETE','/customer/workspace/project-1/telegram/automation/joins',false],
    ]);
    assert.equal(ui.d.querySelector('[data-telegram-joins-disable]'), null);
    assert.equal(ui.d.querySelector('[name=allow_community_joins]').checked, false);
    assert.equal(ui.d.querySelector('[name=max_publishes_per_day]').value, '2');
    assert.equal(ui.d.querySelector('[name=confirm_client_owned_execution]').checked, false);
    assert.equal(Boolean(ui.d.querySelector('[data-telegram-automation-pause]')), status === 'ENABLED');
    assert.deepEqual(ui.errors, []);
  });
}

test('saved work includes a later Telegram draft beyond the old four-row cutoff', async t => {
  const data = structuredClone(fixture);
  let available = true;
  data.autopilot.waiting_experiments = Array.from({length:9}, (_,i) => ({
    experiment_id:'test-draft-'+i,platform:'TELEGRAM',action_type:'COMMENT',status:'DRAFT',action_status:'PREPARED',
  }));
  const ui = await open('/workspace', {query:'?project=project-1',fixture:data,respond(call) {
    if (call.url.endsWith('/community-actions') && !available) return [];
    if (call.url.endsWith('/community-actions')) return [{
      experiment_id:'test-draft-8', platform:'TELEGRAM', action_id:'last-saved-draft', action_type:'COMMENT',
      action_status:'PREPARED', target_url:'https://t.me/demo_group/712', content_text:'Last saved text',
      saved_from_previous_plan:true, review_queue_eligible:false, review_publish_allowed:false,
    }];
  }}); t.after(ui.close);
  assert.match(ui.d.querySelector('#current-work [data-experiment-id="test-draft-8"]').textContent, /Last saved text/);
  available = false;
  ui.w.PartizanChannels.refreshDrafts(); await flush(); await flush();
  assert.doesNotMatch(ui.d.getElementById('current-work').textContent, /Last saved text/);
  assert.equal(ui.d.querySelector('#current-work [data-review-community-action]'), null);
  assert.equal(ui.d.querySelectorAll('#current-work > div').length,9);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('V5 Recent events accepts fresh search and draft records after the report snapshot with separate server cutoffs', async t => {
  const data = acquisitionFixture();
  data.autopilot.autopilot_status = 'ACTIVE';
  const projectId = data.project.project_id;
  const activity = {
    ...activityExample(), as_of:'2026-11-27T22:00:00Z', last_success_at:'2026-11-27T21:38:00Z',
    last_attempt_at:'2026-11-27T21:37:00Z', next_at:'2026-11-28T03:38:00Z',
    execution:{recorded_at:'2026-11-27T21:44:00Z', state:'NOT_SENT', reason_code:'NO_OTHER_ELIGIBLE_TARGET'},
  };
  const actions = [
    {platform:'TELEGRAM', action_id:'fresh', action_type:'COMMENT', action_status:'PREPARED',
      prepared_at:'2026-11-27T21:39:00Z', opportunity_title:'Fresh discussion'},
    {platform:'TELEGRAM', action_id:'later', action_type:'COMMENT', action_status:'PREPARED',
      prepared_at:'2026-11-27T22:01:00.375Z', opportunity_title:'Later discussion'},
    {platform:'TELEGRAM', action_id:'future', action_type:'COMMENT', action_status:'PREPARED',
      prepared_at:'2026-11-27T22:01:01Z', opportunity_title:'Future discussion'},
    {platform:'TELEGRAM', action_id:'oldest', action_type:'COMMENT', action_status:'PREPARED',
      prepared_at:'2026-11-21T23:59:59Z', opportunity_title:'Oldest discussion'},
  ];
  data.performance.periods['7'].publications = [{platform:'TELEGRAM', action_id:'invalid', published_at:'2026-11-27T21:40:00Z', title:'After report'}];
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond(call) {
    if (call.url.endsWith('/channels')) return activityChannels();
    if (call.url.endsWith('/community-actions')) return actions;
    if (call.url.endsWith('/telegram-discovery')) return {activity, stages:[], latest_search:{
      completed_at:activity.last_success_at, access:{checked:6, ready:4, excluded:2, join_required:0},
    }};
  }});
  t.after(ui.close);
  const {w,d} = ui;
  const panel = d.getElementById('activity-timeline');
  assert.match(panel.textContent,/Access checks · 6/);
  assert.match(panel.textContent,/No other Telegram target qualified/);
  assert.match(panel.textContent,/Draft prepared.*Fresh discussion/s);
  assert.match(panel.textContent,/Oldest discussion/);
  const historyStatus = d.querySelector('[data-history-filter=status]');
  historyStatus.value = 'PREPARED';
  historyStatus.dispatchEvent(new w.Event('change', {bubbles:true}));
  const hidden = key => d.querySelector('.community-action-card[data-action-id="' + key + '"]').hidden;
  assert.equal(hidden('fresh'), false);
  assert.equal(hidden('later'), true);
  assert.equal(hidden('oldest'), false);
  assert.doesNotMatch(panel.textContent,/After report|Future discussion|Later discussion/);
  assert.match(panel.querySelector('time[datetime="2026-11-27T21:38:00.000Z"]').textContent,/28 Nov 2026.*00:38 MSK/);
  const lang = d.getElementById('partizan-ui-language');
  lang.value='ru'; lang.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(panel.textContent,/Проверок доступа · 6/);
  assert.match(panel.textContent,/00:38 МСК/);
  const refresh = (id, stamp) => w.dispatchEvent(new w.CustomEvent('partizan:community-actions-rendered',
    {detail:{projectId:id, actions, state:'ready', asOf:new Date(stamp).toUTCString()}}));
  refresh('another-project', '2026-11-27T22:01:01Z');
  assert.doesNotMatch(panel.textContent,/Later discussion/);
  refresh(projectId, '2026-11-27T22:01:00Z');
  assert.match(panel.textContent,/Later discussion/);
  assert.equal(hidden('later'), false);
  assert.equal(hidden('future'), true);
  assert.doesNotMatch(panel.textContent,/Future discussion|After report/);
  refresh(projectId, '2026-11-28T00:00:00Z');
  assert.doesNotMatch(panel.textContent,/Oldest discussion|After report/);
  assert.equal(hidden('oldest'), true);
  assert.match(panel.textContent,/Fresh discussion/);
  assert.deepEqual(mutations(ui), []);
  assert.deepEqual(ui.errors, []);
});

const reviewComment = {
  platform: 'TELEGRAM', action_id: 'sample-comment', action_status: 'PREPARED', action_type: 'COMMENT',
  review_edit_allowed: true, review_publish_allowed: true, review_queue_eligible: true,
  review_sender_label: '@sample_writer', review_sender_account_id: 27,
  target_url: 'https://t.me/sample_space/13', opportunity_title: 'Sample space',
  prepared_at: '2026-11-26T10:01:00Z', content_text: 'Draft for discussion.',
};
const reviewFixture = readActions => open('/workspace', {
  query: '?project=project-1', fixture: acquisitionFixture(),
  respond: manageRespond(manageChannels(), call => {
    if (call.url.endsWith('/telegram/connection')) return {status:'ACTIVE', telegram_user_id:27, username:'sample_writer'};
    if (call.url.endsWith('/community-actions')) return readActions();
  }),
});
const newReviewCheck = (w, executionAt, projectId = 'project-1') => w.dispatchEvent(
  new w.CustomEvent('partizan:telegram-search-rendered', {detail:{projectId, executionAt}}),
);

test('an activity check refreshes the queue, overview and badge without transferring confirmation to changed text', async t => {
  let actions = [];
  const ui = await reviewFixture(() => actions); t.after(ui.close);
  const {d,w} = ui;
  const badge = d.getElementById('task-review-badge');
  const home = d.getElementById('workspace-next-review-open');
  const queue = d.getElementById('workspace-review-queue');
  assert.equal(badge.hidden, true);
  actions = [reviewComment];
  newReviewCheck(w,'2026-11-26T10:05:00Z');
  await flush(); await flush();
  assert.equal(badge.textContent,'1');
  assert.equal(home.dataset.reviewCommunityAction,'sample-comment');
  assert.match(queue.textContent, /@sample_writer/);
  home.click();
  assert.match(d.getElementById('community-action-review').textContent, /@sample_writer/);
  const confirm = d.getElementById('community-action-confirm');
  const publish = d.getElementById('community-action-publish');
  const editor = d.getElementById('community-action-edit');
  confirm.click();
  newReviewCheck(w,'2026-11-26T10:10:00Z');
  await flush();
  assert.equal(confirm.checked,true);
  editor.value = 'My unsaved text';
  editor.dispatchEvent(new w.Event('input'));
  assert.equal(confirm.checked,false);
  newReviewCheck(w,'2026-11-26T10:15:00Z');
  await flush();
  assert.equal(d.getElementById('community-action-edit'),editor);
  assert.equal(editor.value,'My unsaved text');
  assert.equal(editor.readOnly,false);
  actions = [{...reviewComment, content_text:'Changed in another session.'}];
  newReviewCheck(w,'2026-11-26T10:20:00Z');
  await flush();
  assert.equal(editor.value,'My unsaved text');
  assert.equal(editor.readOnly,true);
  assert.equal(confirm.disabled,true);
  assert.equal(publish.hidden,true);
  assert.equal(d.getElementById('community-action-save').hidden,true);
  assert.match(d.getElementById('community-action-policy-note').textContent, /reopen the draft/);
  assert.match(queue.textContent, /Changed in another session/);
  d.getElementById('community-action-close').click();
  home.click();
  confirm.click();
  actions = [{...reviewComment, review_sender_account_id:28, review_sender_label:'@another_writer'}];
  newReviewCheck(w,'2026-11-26T10:25:00Z');
  await flush();
  assert.equal(confirm.checked,false);
  assert.equal(publish.hidden,true);
  assert.equal(badge.hidden,true);
  assert.match(queue.textContent, /Telegram account changed/);
  assert.doesNotMatch(queue.textContent, /@another_writer|@sample_writer/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('navigation distinguishes group plan eligibility from access and keeps all previous drafts readable separately', async t => {
  let actions = [reviewComment];
  const ui = await reviewFixture(() => actions); t.after(ui.close);
  const {d,w} = ui;
  const old = {...reviewComment, saved_from_previous_plan:true, review_blocker_code:'PREVIOUS_PLAN',
    review_queue_eligible:false, review_publish_allowed:false, review_edit_allowed:false};
  actions = [
    ...Array.from({length:6}, (_,i) => ({...old, action_id:'old-'+i, prepared_at:'2026-11-2'+i+'T11:03:00Z'})),
    {...old, content_text:'The retained comment.'},
    {...reviewComment, action_id:'waiting', action_type:'STANDALONE_POST', target_url:'https://t.me/sample_group',
      review_only:true, review_publish_allowed:false, review_blocker_code:'GROUP_IDENTITY_REQUIRED',
      review_destination_title:'Sample group', review_access_status:'READY', review_access_checked_at:'2026-11-26T11:20:00Z'},
  ];
  d.querySelector('.ws-nav [data-workspace-section=review]').click();
  await flush(); await flush();
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  assert.equal(d.getElementById('workspace-next-review-open').textContent,'What blocks sending?');
  const queue = d.getElementById('workspace-review-queue');
  assert.equal(queue.querySelectorAll('[data-review-community-action]').length,1);
  assert.match(queue.textContent,/Sender missing from group plan/);
  assert.doesNotMatch(queue.textContent,/Waiting for group access|The retained comment/);
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-review').textContent,/Writing allowed at last check/);
  assert.match(d.getElementById('community-action-policy-note').textContent,/current plan does not include/);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  d.getElementById('community-action-close').click();
  const previous = d.getElementById('review-previous-drafts');
  assert.equal(previous.hidden,false);
  assert.equal(previous.querySelectorAll('button').length,7);
  previous.open = true;
  newReviewCheck(w,'2026-11-26T11:45:00Z');
  await flush();
  assert.equal(previous.open,true);
  assert.equal(previous.querySelector('button').dataset.reviewCommunityAction,'sample-comment');
  previous.querySelector('button').click();
  assert.match(d.getElementById('community-action-review').textContent,/The retained comment/);
  assert.equal(d.getElementById('community-action-edit'),null);
  for (const id of ['publish','confirm-label','save','skip']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

const groupPreview = {
  ...reviewComment, action_id:'preview', action_type:'STANDALONE_POST', target_url:'https://t.me/sample_group',
  review_destination_title:'Sample group', review_only:true, review_publish_allowed:false,
  review_blocker_code:'GROUP_IDENTITY_REQUIRED', review_group_reason:'CHANNEL_COMMENTS_ONLY', review_preview_only:true,
  review_access_status:'READY', review_access_checked_at:'2026-11-26T11:20:00Z', prepared_at:'2026-11-26T11:25:00Z',
};

test('a group reply preview keeps the exact source message and cannot send', async t => {
  const reply = {...groupPreview, action_id:'reply', action_type:'REPLY', target_url:'https://t.me/sample_group/45',
    context_text:'Which date works best?', content_text:'I can join on Friday.'};
  const ui = await reviewFixture(() => [reply]); t.after(ui.close);
  const {d,w} = ui;
  const queue = d.getElementById('workspace-review-queue');
  assert.match(queue.textContent,/Group reply.*cannot send replies to group members/s);
  assert.doesNotMatch(queue.textContent,/standalone/i);
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  queue.querySelector('button').click();
  const dialog = d.getElementById('community-action-review');
  assert.equal(dialog.querySelector('a').href,reply.target_url);
  assert.match(dialog.textContent,/Open original message.*Which date works best\?/s);
  assert.equal(d.getElementById('community-action-title').textContent,'Group reply preview');
  assert.equal(d.getElementById('community-action-edit').value,reply.content_text);
  for (const id of ['confirm-label','publish','setup','checks']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  for (const id of ['save','skip']) assert.equal(d.getElementById('community-action-'+id).hidden,false);
  d.getElementById('community-action-close').click();
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(queue.textContent,/Ответ в группе.*Отправка ответов участникам группы недоступна/s);
  queue.querySelector('button').click();
  assert.match(dialog.textContent,/Открыть исходное сообщение/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('a saved group reply requires a new confirmation when its exact target becomes eligible', async t => {
  const reply = {...groupPreview, action_id:'reply', action_type:'REPLY', target_url:'https://t.me/sample_group/45',
    context_text:'Which date works best?', content_text:'I can join on Friday.'};
  let actions = [reply];
  const ui = await reviewFixture(() => actions); t.after(ui.close);
  const {d,w} = ui;
  const queue = d.getElementById('workspace-review-queue');
  assert.ok(queue.querySelector('[data-draft-state=preview]'));
  actions = [{...reply, review_blocker_code:null, review_group_reason:null, review_preview_only:false,
    review_publish_allowed:true}];
  newReviewCheck(w,'2026-11-26T11:35:00Z'); await flush(); await flush();
  queue.querySelector('[data-draft-state=ready] button').click();
  const dialog = d.getElementById('community-action-review');
  assert.equal(dialog.querySelector('a').href,reply.target_url);
  assert.match(dialog.textContent,/Open original message.*Which date works best\?/s);
  const publish = d.getElementById('community-action-publish');
  assert.equal(publish.hidden,false);
  assert.equal(publish.disabled,true);
  d.getElementById('community-action-confirm').click();
  assert.equal(publish.disabled,false);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('a replaced group preview remains readable outside the active queue and ordinary skips stay out', async t => {
  const archived = {...groupPreview, action_status:'SKIPPED', experiment_status:'CANCELLED',
    review_archived:true, saved_from_previous_plan:true, review_preview_only:false, review_edit_allowed:false,
    review_queue_eligible:false, review_blocker_code:'PREVIOUS_PLAN', review_group_reason:null,
    content_text:'Preserve this edited draft.'};
  const skipped = {...archived, action_id:'skipped', review_archived:false, saved_from_previous_plan:false};
  const ui = await reviewFixture(() => [archived, skipped]); t.after(ui.close);
  const {d} = ui;
  assert.equal(d.getElementById('workspace-review-queue').querySelectorAll('[data-draft-state]').length,0);
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  assert.equal(d.getElementById('workspace-next-review').hidden,true);
  const previous = d.getElementById('review-previous-drafts');
  assert.equal(previous.hidden,false);
  assert.equal(previous.querySelectorAll('button').length,1);
  previous.open = true;
  previous.querySelector('button').click();
  assert.match(d.getElementById('community-action-review').textContent,/Preserve this edited draft\./);
  assert.match(d.getElementById('community-action-policy-note').textContent,/conversation changed/);
  assert.equal(d.getElementById('community-action-edit'),null);
  for (const id of ['publish','confirm-label','save','skip','setup','checks']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('a group preview explains Telegram access versus the Partizan assignment without offering confirmation', async t => {
  const data = acquisitionFixture(); data.autopilot.autopilot_status = 'ACTIVE';
  const activity = activityExample();
  const ui = await open('/workspace', {query:'?project=project-1', fixture:data, respond:manageRespond(manageChannels(), call => {
    if (call.url.endsWith('/telegram/connection')) return {status:'ACTIVE', telegram_user_id:27, username:'sample_writer'};
    if (call.url.endsWith('/community-actions')) return [groupPreview];
    if (call.url.endsWith('/telegram-discovery')) return {activity, latest_search:{
      started_at:activity.last_attempt_at, completed_at:activity.last_success_at, access:null, drafts_prepared:null,
    }};
  })}); t.after(ui.close);
  const {d,w} = ui;
  const summary = () => d.querySelector('#discovery-activity-status [data-latest-search-review]').textContent;
  assert.match(summary(), /For preview only: 1/);
  assert.doesNotMatch(summary(), /needs review now|cannot be sent/);
  assert.equal(d.getElementById('task-review-badge').hidden, true);
  const home = d.getElementById('workspace-next-review');
  assert.equal(home.dataset.reviewReady, 'false');
  assert.match(home.textContent, /Preview only.*Channel comments only.*Open draft/s);
  const queue = d.getElementById('workspace-review-queue');
  assert.match(queue.textContent, /Preview only.*only for comments on channel posts/s);
  assert.doesNotMatch(queue.querySelector('[data-draft-state=preview]').textContent, /waiting|ready for your confirmation|What blocks sending/i);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(summary(), /Только для просмотра: 1/);
  assert.match(queue.textContent, /Только для просмотра.*разрешены только комментарии к постам в каналах/s);
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-review').textContent, /Право писать подтверждено при проверке/);
  assert.match(d.getElementById('community-action-policy-note').textContent, /Отправка отдельного сообщения в группу недоступна/);
  for (const id of ['confirm-label','publish','setup','checks']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  for (const id of ['save','skip']) assert.equal(d.getElementById('community-action-'+id).hidden,false);
  const editor = d.getElementById('community-action-edit');
  editor.value = 'Изменённый текст'; editor.dispatchEvent(new w.Event('input'));
  assert.equal(d.getElementById('community-action-save').disabled,false);
  assert.equal(d.getElementById('community-action-confirm').disabled,true);
  assert.match(d.getElementById('community-action-edit-tip').textContent, /Изменится только текст черновика/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('previews have their own filter and lose old account information when a sender changes', async t => {
  const preview = {...groupPreview, review_group_reason:'GROUP_FORMAT_NOT_ALLOWED'};
  const waiting = {...groupPreview, action_id:'checking', review_blocker_code:'WAITING_FOR_GROUP_ACCESS',
    review_preview_only:false, review_group_reason:null, review_access_status:null, review_access_checked_at:null,
    prepared_at:'2026-11-26T11:05:00Z'};
  let actions = [preview, waiting, reviewComment];
  const ui = await reviewFixture(() => actions); t.after(ui.close);
  const {d,w} = ui;
  const queue = d.getElementById('workspace-review-queue');
  assert.deepEqual([...queue.querySelectorAll('[data-draft-state]')].map(card => card.dataset.draftState), ['ready','waiting','preview']);
  assert.equal(d.getElementById('task-review-badge').textContent, '1');
  assert.equal(d.getElementById('workspace-next-review-open').dataset.reviewCommunityAction, reviewComment.action_id);
  assert.match(d.getElementById('review-toolbar').textContent, /Ready · 1.*Waiting · 1.*Preview only · 1/s);
  const filter = d.querySelector('[data-review-filter=preview]');
  assert.equal(filter.hidden, false); filter.click();
  assert.equal(queue.querySelector('[data-draft-state=waiting]').hidden, true);
  assert.equal(queue.querySelector('[data-draft-state=ready]').hidden, true);
  const card = queue.querySelector('[data-draft-state=preview]');
  assert.equal(card.hidden, false);
  assert.match(card.textContent, /exclude standalone messages to groups/);
  card.querySelector('button').click();
  actions = [{...preview, review_sender_account_id:28, review_sender_label:'@new_writer'}];
  newReviewCheck(w,'2026-11-26T11:35:00Z'); await flush(); await flush();
  assert.equal(filter.hidden, true);
  assert.equal(d.querySelector('[data-review-filter=all]').getAttribute('aria-pressed'), 'true');
  assert.equal(queue.querySelector('[data-draft-state=waiting]').hidden, false);
  assert.match(queue.textContent, /Telegram account changed/);
  assert.doesNotMatch(queue.textContent, /@new_writer|@sample_writer|exclude standalone|Preview only/);
  assert.doesNotMatch(d.getElementById('community-action-modal').textContent, /Writing allowed|Group messages unavailable|exclude standalone/);
  assert.equal(d.getElementById('community-action-edit').readOnly, true);
  assert.equal(d.getElementById('community-action-publish').hidden, true);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('a late queue response cannot replace newer results or recover a draft from another project', async t => {
  let hold = false, release;
  const ui = await reviewFixture(() => {
    if (!hold) return [reviewComment];
    hold = false;
    return new Promise(resolve => { release = () => resolve([]); });
  }); t.after(ui.close);
  const {d,w} = ui;
  const count = () => ui.calls.filter(call => call.url.endsWith('/community-actions')).length;
  const before = count();
  newReviewCheck(w,'2026-11-26T11:15:00Z','other'); await flush();
  assert.equal(count(),before);
  hold = true;
  newReviewCheck(w,'2026-11-26T11:20:00Z'); await flush();
  d.querySelector('.ws-nav [data-workspace-section=review]').click(); await flush();
  assert.ok(count() >= before + 2);
  release(); await flush();
  assert.equal(d.getElementById('task-review-badge').textContent,'1');
  d.querySelector('#workspace-review-queue button').click();
  hold = true;
  newReviewCheck(w,'2026-11-26T11:25:00Z'); await flush();
  const readsBeforeSwitch = count();
  w.history.replaceState({},'', '/workspace?project=other');
  w.dispatchEvent(new w.CustomEvent('partizan:workspace-loading',{detail:{projectId:'other'}}));
  release(); await flush();
  assert.equal(d.getElementById('community-action-modal'),null);
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  assert.equal(count(),readsBeforeSwitch,'wait for the new project snapshot before reading its queue');
  assert.equal(d.getElementById('workspace-next-review-title').textContent,'');
  assert.doesNotMatch(d.getElementById('workspace-review-queue').textContent,/sample_writer/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('Telegram targets distinguish fresh discussions from history and keep details open on refresh', async t => {
  const target = {
    platform:'TELEGRAM', kind:'COMMENT', status:'ACTIVE', freshness:'NEW', publishability:'READY',
    url:'https://t.me/channel_demo/123', title:'Current topic — latest participation surface',
    last_checked_at:'2026-12-15T23:08:00Z', rationale:'Topic summary', opportunity_id:'current',
  };
  const historical = Array.from({length:15}, (_, i) => ({ ...target, title:'History '+i,
    url:'https://t.me/channel_demo/'+(i+1), opportunity_id:'history-'+i, status:'STALE', freshness:'STALE' }));
  const active = Array.from({length:9}, (_, i) => ({ ...target, title:'Reply '+i, kind:'REPLY',
    url:'https://t.me/reply_demo_'+i+'/88', opportunity_id:'reply-'+i, freshness:'EXPIRING_SOON' }));
  const archived = [
    {...target, opportunity_id:'checked', title:'Access failed', publishability:'PRECHECK_FAILED'},
    {...target, opportunity_id:'past', title:'Past draft', status:'DISMISSED'},
    {...target, opportunity_id:'missing', title:'Missing post ID', url:'https://t.me/channel_demo'},
    {...target, opportunity_id:'unknown', title:'Unknown freshness', freshness:null},
    ...historical,
  ];
  let rows = [target, ...active, ...archived];
  const ui = await open('/workspace', { query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/live-opportunities') ? rows : undefined,
  }); t.after(ui.close);
  const {d,w} = ui;
  const panel = d.getElementById('live-opportunities-panel');
  assert.equal(panel.querySelector('.live-opportunities-count').textContent,'10 active');
  assert.equal(panel.querySelectorAll('.live-opportunities-history article').length,19);
  const first = panel.querySelector('[data-saved-target="current"]');
  assert.match(first.textContent,/Channel comment.*16 Dec.*02:08 MSK/);
  assert.equal(first.closest('.live-opportunities-history'),null);
  assert.match(panel.querySelector('[data-saved-target="reply-8"]').textContent,/Group reply/);
  assert.doesNotMatch(panel.querySelector('.live-opportunities-history').textContent,/Current topic|Reply 8/);
  panel.querySelector('.live-opportunities-history').open = true;
  const expanded = '[data-saved-target="history-14"] details';
  panel.querySelector(expanded).open = true;
  rows = [active[0], ...archived.reverse(), target, ...active.slice(1)];
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(panel.querySelector('.live-opportunities-history').open,true);
  assert.equal(panel.querySelector(expanded).open,true);
  assert.equal(panel.querySelector('[data-saved-target="history-13"] details').open,false);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(panel.querySelector('[data-saved-target="current"]').textContent,/Комментарий к посту канала.*МСК/);
  assert.equal(panel.querySelector(expanded).open,true);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('Telegram search shows earlier inspected candidates, a later cooldown and only linked drafts in both locales', async t => {
  const sample = acquisitionFixture(); sample.autopilot.autopilot_status = 'ACTIVE';
  const activity = activityExample();
  activity.execution = {state:'WAITING_APPROVAL', recorded_at:activity.last_success_at,
    message:'This check recorded that a prepared action needed approval. See Review queue for current drafts.'};
  activity.publishing = {state:'REVIEW_REQUIRED',
    message:'Each Telegram message requires your approval. Open Review queue for drafts that need a decision.'};
  const pass = {stage:'native', status:'COMPLETED', label:'Telegram search', source:'Telegram',
    detail:'Telegram returned community candidates', search_query:'books <script>bad()</script>', candidate_count:1,
    inspected_count:4, unseen_count:3, inspection_partial:true};
  const cooldown = {stage:'native', status:'DEFERRED_COOLDOWN', label:'Telegram search',
    detail:'Recent Telegram query is on cooldown', next_attempt_at:'2000-01-01T00:00:00Z', candidate_count:0};
  const result = {completed_at:activity.last_success_at, draftable_targets:2, drafts_prepared:1,
    access:{checked:6,ready:4,join_required:0,excluded:2,blocked:0,check_failed:2,other:0},
    rounds:[{started_at:activity.last_attempt_at, complete:true, stages:[pass]},
      {started_at:activity.last_success_at, complete:true, stages:[cooldown]}],
  };
  const ui = await open('/workspace', {query:'?project=project-1',fixture:sample,
    respond:call => call.url.endsWith('/telegram-discovery') ? {
      activity, latest_search:result, last_telegram_query:{started_at:activity.last_attempt_at, complete:true, stages:[pass]}, last_run_complete:true, last_run_at:activity.last_success_at, stages:[cooldown],
    } : undefined,
  }); t.after(ui.close);
  const {d,w} = ui;
  const detail = d.querySelector('.discovery-source-details');
  detail.open = true;
  assert.equal(detail.querySelectorAll('.tg-discovery-row').length,2);
  assert.equal(detail.querySelector('script'),null);
  assert.match(detail.textContent,/books <script>.*Communities inspected · 4.*Previously unknown · 3.*could not be checked.*Recorded wait ended/s);
  const summary = d.querySelector('#discovery-activity-status');
  assert.match(summary.querySelector('[data-latest-search-targets]').textContent,/eligible for drafting.*2/);
  assert.match(summary.querySelector('[data-latest-search-drafts]').textContent,/1 draft prepared from this search/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.equal(detail.open,true);
  assert.match(detail.textContent,/Поиск в Telegram.*Проверено сообществ · 4.*Из них ранее не было в базе · 3.*требовалась пауза.*срок ожидания истёк/s);
  assert.doesNotMatch(detail.textContent,/Telegram search|cooldown|Communities inspected/i);
  assert.match(summary.querySelector('.telegram-activity-outcome').textContent,/На момент проверки.*согласования/);
  assert.match(summary.querySelector('.telegram-publishing-status').textContent,/Каждое сообщение в Telegram/);
  assert.match(summary.querySelector('[data-latest-search-drafts]').textContent,/подготовлено черновиков · 1/);
  result.rounds = [result.rounds[1]];
  pass.detail = 'Audience fit or access was unconfirmed at the time of this search';
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(detail.querySelectorAll('.tg-discovery-row').length,2);
  assert.match(detail.textContent,/Последняя сохранённая попытка запроса в Telegram.*books <script>/s);
  assert.match(detail.textContent,/На момент поиска аудитория или доступ ещё не были подтверждены/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

const poolUrl = '/customer/workspace/project-1/telegram-pool';
const ownerPool = () => ({
  ...acquisitionFixture(), account:{...account, account_id:'test-owner'}, telegram_pool_available:true,
});
const poolRow = {
  id:'11111111-1111-4111-8111-111111111111', revision:2, status:'CODE_REQUIRED', phone_mask:'+*******0123',
  attempt_id:'22222222-2222-4222-8222-222222222222', expires_at:'2099-01-01T00:00:00Z',
};
async function openPool(ui) {
  ui.d.querySelector('.ws-nav [data-tab="settings"]').click();
  await flush();
  const entry = ui.d.getElementById('settings-telegram-pool');
  assert.equal(entry.hidden, false);
  entry.click();
  await flush();
  return ui.d.getElementById('telegram-pool');
}

test('the pool is private even when cost reporting is available', async t => {
  const ui = await open('/workspace', {fixture:{...ownerPool(),llm_costs_available:true,telegram_pool_available:false}});
  t.after(ui.close);
  const entry = ui.d.getElementById('settings-telegram-pool');
  assert.equal(entry.hidden, true);
  entry.click();
  assert.equal(ui.d.getElementById('telegram-pool').open, false);
  assert.ok(!ui.calls.some(c => c.url.startsWith(poolUrl)));
  assert.deepEqual(ui.errors, []);
});

test('adding Telegram submits only explicit owner-scoped requests, including optional 2FA', async t => {
  const options = [];
  const ui = await open('/workspace', {fixture:ownerPool(), beforeScripts(w) {
    const fetch = w.fetch;
    w.fetch = (url, init) => {
      if (String(url).startsWith(poolUrl)) options.push([init.mode, init.cache, init.credentials, init.redirect, init.headers['X-Partizan-Workspace-Pool']]);
      return fetch(url, init);
    };
  }, respond:call => {
    if (call.url === poolUrl) return {accounts:[]};
    if (call.url === poolUrl + '/start') return poolRow;
    if (call.url.endsWith('/verify-code')) return {...poolRow, revision:4, status:'PASSWORD_REQUIRED'};
    if (call.url.endsWith('/verify-password')) return {...poolRow, revision:6, status:'AUTHORIZED', session_status:'ACTIVE', username:'mock_sender'};
  }});
  t.after(ui.close);
  assert.equal(ui.calls.some(c => c.url.startsWith(poolUrl)), false);
  const dialog = await openPool(ui);
  assert.match(dialog.textContent, /current sender stays connected/);
  assert.equal(dialog.querySelector('input'), null);
  dialog.querySelector('.button').click();
  assert.equal(mutations(ui).length, 0);
  const phone = dialog.querySelector('input');
  phone.value = '123';
  dialog.querySelector('[type=submit]').click();
  assert.equal(mutations(ui).length, 0);
  assert.match(dialog.textContent, /country code/);
  phone.value = '+1 202 555 0123';
  const start = dialog.querySelector('[type=submit]');
  start.click(); start.click(); await flush();
  assert.equal(phone.value, '');
  const code = dialog.querySelector('#telegram-pool-code');
  assert.equal(code.autocomplete, 'one-time-code');
  assert.equal(dialog.querySelector('[type=password]'), null);
  code.value = '000123';
  dialog.querySelector('[type=submit]').click(); await flush();
  assert.equal(code.value, '');
  const password = dialog.querySelector('input[type=password]');
  assert.equal(password.maxLength, 256);
  password.value = ' synthetic secret ';
  dialog.querySelector('[type=submit]').click(); await flush();
  assert.equal(password.value, '');
  assert.match(dialog.textContent, /@mock_sender.*Added to the pool/s);
  assert.equal(dialog.querySelector('input'), null);
  const posts = mutations(ui);
  assert.deepEqual(posts.map(c => c.url), [poolUrl+'/start',poolUrl+'/'+poolRow.id+'/verify-code',poolUrl+'/'+poolRow.id+'/verify-password']);
  assert.deepEqual(Object.keys(posts[0].body).sort(), ['idempotency_key','phone']);
  assert.equal(posts[0].body.phone, '+12025550123');
  assert.match(posts[0].body.idempotency_key, /^[a-f0-9-]{32,36}$/);
  assert.deepEqual(posts[1].body, {expected_revision:2,attempt_id:poolRow.attempt_id,code:'000123'});
  assert.deepEqual(posts[2].body, {expected_revision:4,attempt_id:poolRow.attempt_id,password:' synthetic secret '});
  assert.equal(options.length, 4);
  for (const meta of options) assert.deepEqual(meta, ['same-origin','no-store','same-origin','error','1']);
  for (const text of [dialog.outerHTML,ui.w.location.href,JSON.stringify(ui.w.localStorage),JSON.stringify(ui.w.sessionStorage)])
    assert.doesNotMatch(text, /12025550123|000123|synthetic secret/);
  assert.deepEqual(ui.errors, []);
});

test('Russian pool resumes only on request and clears inputs and late responses on close or access loss', async t => {
  let release;
  const ui = await open('/workspace', {fixture:ownerPool(), respond:async call => {
    if (call.url === poolUrl) return {accounts:[poolRow]};
    if (call.url.endsWith('/verify-code')) {
      await new Promise(resolve => {release = resolve;});
      return {...poolRow,revision:4,status:'PASSWORD_REQUIRED'};
    }
  }});
  t.after(ui.close);
  const lang=ui.d.getElementById('partizan-ui-language');
  lang.value='ru'; lang.dispatchEvent(new ui.w.Event('change',{bubbles:true})); await flush();
  const dialog = await openPool(ui);
  assert.match(dialog.textContent, /Пул аккаунтов.*Продолжить вход.*Добавить Telegram/s);
  dialog.querySelector('article button').click();
  const code = dialog.querySelector('input');
  code.value = '000123';
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading', {
    detail:{projectId:project.project_id,refreshing:true},
  }));
  assert.equal(code.value, '000123');
  dialog.querySelector('#telegram-pool-close').click();
  assert.equal(code.value, '');
  assert.equal(dialog.querySelector('input'), null);
  assert.doesNotMatch(dialog.textContent, /0123/);
  assert.equal(mutations(ui).length, 0);
  ui.d.getElementById('settings-telegram-pool').click(); await flush();
  dialog.querySelector('article button').click();
  dialog.querySelector('input').value = '000123';
  dialog.querySelector('[type=submit]').click(); await flush();
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-snapshot', {
    detail:{projectId:project.project_id,data:{...ownerPool(),telegram_pool_available:false}},
  }));
  release(); await flush();
  assert.equal(dialog.open, false);
  assert.equal(ui.d.getElementById('settings-telegram-pool').hidden, true);
  assert.equal(dialog.querySelector('input'), null);
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('pool status never echoes unmasked identifiers or retries login automatically', async t => {
  const ui = await open('/workspace', {fixture:ownerPool(), respond:call => {
    if (call.url === poolUrl) return {accounts:[
      {...poolRow,status:'EXPIRED',phone_mask:'+12025550123'},
      {...poolRow,id:'33333333-3333-4333-8333-333333333333',status:'RETRY_REQUIRED',retry_after:'2099-01-01T00:00:00Z'},
      {...poolRow,id:'44444444-4444-4444-8444-444444444444',status:'RECONCILIATION_REQUIRED'},
      {...poolRow,id:'55555555-5555-4555-8555-555555555555',status:'VERIFYING_CODE',expires_at:'2020-01-01T00:00:00Z'},
    ]};
    if (call.url === poolUrl+'/'+poolRow.id+'/start') return {...poolRow,revision:5};
  }});
  t.after(ui.close);
  const dialog = await openPool(ui);
  assert.doesNotMatch(dialog.textContent, /12025550123/);
  assert.match(dialog.textContent, /code expired.*Try again after.*Contact support/s);
  assert.match(dialog.textContent, /needs manual review/);
  assert.equal(dialog.querySelectorAll('article button').length, 1);
  assert.deepEqual(mutations(ui), []);
  dialog.querySelector('article button').click(); await flush();
  assert.equal(mutations(ui).length, 1);
  assert.equal(mutations(ui)[0].body.expected_revision, 2);
  assert.ok(dialog.querySelector('#telegram-pool-code'));
  assert.deepEqual(ui.errors, []);
});

const allocationExample = () => ({
  status:'ADD_SECOND', enabled:false, draft_only:true, current:'first_author', candidate:'other_author',
  one:1, two:2, extra:1, unique_targets:3, project_remaining:3, budget_limit:null,
  checked_at:new Date().toISOString(), valid_until:new Date(Date.now()+60000).toISOString(),
  reasons:['EXTRA_COVERAGE','DRAFT_CAPACITY_ONLY'], assigned_targets:0, drafts:[], history:[],
});

test('pool compares shared draft capacity and only explicit clicks toggle auto-selection', async t => {
  const plan = allocationExample(), headers = [];
  const draft = {author:plan.candidate, community:'example', text:'<script>example</script> draft'};
  const ui = await open('/workspace', {fixture:ownerPool(), beforeScripts(w) {
    const fetch = w.fetch;
    w.fetch = (url, init) => {
      if (url === poolUrl) headers.push(init.headers['X-Partizan-Pool-Allocation']);
      return fetch(url,init);
    };
  }, respond:call => {
    if (call.url === poolUrl) return {accounts:[], allocation:plan};
    if (call.url === poolUrl+'/allocation') return {accounts:[], allocation:call.body.enabled ? {
      ...plan, enabled:true, status:'ASSIGNED', assigned_targets:1, drafts:[draft],
      history:[{...draft,created_at:plan.checked_at}, {...draft, text:'previous draft', created_at:plan.checked_at}],
    } : plan};
  }});
  t.after(ui.close);
  const dialog = await openPool(ui);
  assert.deepEqual(headers, ['1']);
  assert.match(dialog.textContent, /The second account cannot join groups, send messages or change its profile/);
  assert.match(dialog.textContent, /channel and group drafts/);
  assert.match(dialog.textContent, /a standalone message in one group count once/);
  assert.match(dialog.textContent, /@first_author.*Candidate @other_author.*24 hours/s);
  assert.match(dialog.textContent, /placement price unknown/);
  assert.doesNotMatch(dialog.textContent, /remain unassigned|Budget limit in placements|<script>/);
  assert.deepEqual(Array.from(dialog.querySelectorAll('.pool-comparison dd'), n => n.textContent), ['1','2','+1']);
  assert.deepEqual(mutations(ui), []);
  const enable = dialog.querySelector('.pool-toggle');
  enable.click(); enable.click(); await flush();
  assert.match(dialog.textContent, /assigned to drafts.*Assigned @other_author.*<script>example.*previous draft/s);
  assert.match(dialog.textContent, /The second account cannot join groups/);
  assert.equal(dialog.querySelectorAll('.pool-draft').length, 2);
  assert.equal(dialog.querySelector('.pool-history .pool-draft').textContent.includes('previous draft'),true);
  assert.equal(dialog.querySelector('.pool-plan script,.pool-plan a,.pool-plan input'), null);
  assert.equal(dialog.querySelectorAll('.pool-plan button').length, 1);
  dialog.querySelector('.pool-toggle').click(); await flush();
  assert.doesNotMatch(dialog.textContent,/assigned to drafts|previous draft/);
  assert.deepEqual(mutations(ui).map(c => [c.method,c.url,c.body]), [
    ['POST',poolUrl+'/allocation',{enabled:true}], ['POST',poolUrl+'/allocation',{enabled:false}],
  ]);
  assert.deepEqual(ui.errors, []);
});

test('pool never confuses an unknown result with zero gain, nor an expired draft with active work', async t => {
  const plan = {...allocationExample(), status:'NEED_DATA', enabled:true, one:0, two:null, extra:null,
    reasons:['PRIVATE_ERROR_1234','ACCESS_UNVERIFIED'], candidate:'+12025550123',
    drafts:[{text:'hidden draft'}],history:[{text:'view only'}],
    last_assignment:{candidate:'previous_author', one:1, two:2, extra:1, checked_at:'2026-12-19T10:15:00Z', assigned_targets:1},
    last_search:{total:5,eligible:0,checked_at:'2026-12-19T10:10:00Z',partial:true,reasons:{
      SENDER_UNAVAILABLE:1, TARGET_UNVERIFIED:3, PENDING:1, SECRET_PROVIDER_NOTE:22, JOIN_REQUIRED:0,
    }}};
  const ui = await open('/workspace',{fixture:ownerPool(), respond:c => c.url === poolUrl ? {accounts:[],allocation:plan} : undefined});
  t.after(ui.close);
  const lang=ui.d.getElementById('partizan-ui-language');
  lang.value='ru'; lang.dispatchEvent(new ui.w.Event('change',{bubbles:true})); await flush();
  const dialog = await openPool(ui);
  const refresh = async () => {dialog.querySelector('.pool-actions .text-button').click(); await flush();};
  assert.match(dialog.textContent,/недостаточно данных.*ещё не подтверждён.*Только просмотр.*view only/s);
  assert.doesNotMatch(dialog.textContent,/PRIVATE_ERROR|12025550123|hidden draft|SECRET_PROVIDER_NOTE|Нужно вступить/);
  assert.match(dialog.querySelector('.pool-search').textContent,
    /Прошлый поиск · Основной аккаунт.*Подошло для черновиков · 0 из 5.*Формат недоступен отправителю1.*пост не подтверждены3/s);
  assert.match(dialog.querySelector('.pool-search').textContent,/только для части целей/);
  assert.match(dialog.querySelector('.pool-last-assignment').textContent,
    /Последнее назначение · @previous_author · Прирост \+1.*Назначено обсуждений · 1.*Прирост\+1/s);
  assert.deepEqual(Array.from(dialog.querySelectorAll('.pool-plan > .pool-comparison dd'), n => n.textContent), ['0','—','—']);
  Object.assign(plan, {status:'KEEP_ONE',one:1,two:1,extra:0,reasons:['PROJECT_LIMIT']});
  await refresh();
  assert.match(dialog.textContent, /Достаточно одного аккаунта.*Прирост0.*общий лимит/s);
  Object.assign(plan, {status:'BLOCKED',one:null,two:null,extra:null,project_remaining:null,valid_until:null,
    reasons:['telegram_capacity_unknown']});
  await refresh();
  assert.match(dialog.textContent, /Пока не удалось подтвердить остаток лимита/);
  assert.doesNotMatch(dialog.textContent, /Остаток лимита проекта|общий лимит проекта исчерпан|TELEGRAM_CAPACITY_UNKNOWN/i);
  assert.equal(dialog.querySelector('.pool-plan > .pool-comparison'), null);
  Object.assign(plan, {project_remaining:0,reasons:['telegram_limit_reached']});
  await refresh();
  assert.match(dialog.textContent, /Общий лимит проекта исчерпан.*Остаток лимита проекта0/s);
  assert.doesNotMatch(dialog.textContent, /не удалось подтвердить остаток лимита/);
  Object.assign(plan,{status:'ASSIGNED',assigned_targets:1,valid_until:'2000-01-01T00:00:00Z'});
  await refresh();
  assert.match(dialog.textContent,/Обновите список.*view only/s);
  assert.doesNotMatch(dialog.textContent,/подключён к черновикам|hidden draft/);
  assert.equal(dialog.querySelector('.pool-plan > .pool-comparison'), null);
  plan.draft_only=false;
  await refresh();
  assert.equal(dialog.querySelector('.pool-plan'),null);
  assert.deepEqual(mutations(ui),[]);
  assert.deepEqual(ui.errors,[]);
});

test('pool distinguishes unmeasured targets, stale source and present exclusion reasons', async t => {
  const plan = {...allocationExample(), status:'NEED_DATA', enabled:true, one:null, two:null, extra:null,
    valid_until:null, unique_targets:0, reasons:['TARGET_STALE','NO_FRESH_TARGETS'],
    target_observation:{registry_rows:2, reasons:{TARGET_STALE:2, SECRET_PROVIDER_NOTE:17}}};
  const ui = await open('/workspace',{fixture:ownerPool(), respond:c => c.url === poolUrl ? {accounts:[],allocation:plan} : undefined});
  t.after(ui.close);
  const lang=ui.d.getElementById('partizan-ui-language');
  lang.value='ru'; lang.dispatchEvent(new ui.w.Event('change',{bubbles:true})); await flush();
  const dialog = await openPool(ui);
  const refresh = async () => {dialog.querySelector('.pool-actions .text-button').click(); await flush();};
  assert.match(dialog.textContent,/Нужно подтвердить актуальность проверок найденных площадок/);
  assert.match(dialog.querySelector('.pool-target-observation').textContent,
    /Записей в реестре · 2.*Проверка площадки устарела или её время не подтверждено2/s);
  assert.doesNotMatch(dialog.textContent,/следующего поиска|SECRET_PROVIDER_NOTE/);
  for (const [code, expected] of [
    ['RESTRICTED', /Действуют ограничения сообщества/],
    ['ALREADY_HANDLED', /Эти обсуждения уже обработаны/],
    ['AUDIENCE_UNCONFIRMED', /Соответствие аудитории не подтверждено/],
    ['NO_ACTIVE_PLAN', /В действующем плане пока нет подходящих обсуждений/],
  ]) {
    Object.assign(plan,{reasons:[code,'NO_FRESH_TARGETS'],target_observation:{registry_rows:2,reasons:{[code]:2}}});
    await refresh();
    assert.match(dialog.textContent,expected);
    assert.doesNotMatch(dialog.textContent,/следующего поиска/);
  }
  Object.assign(plan,{reasons:['TARGET_STALE','ACCESS_UNVERIFIED','NO_FRESH_TARGETS'],
    target_observation:{registry_rows:2,reasons:{TARGET_STALE:1,ACCESS_UNVERIFIED:2}}});
  await refresh();
  assert.match(dialog.querySelector('.pool-target-observation').textContent,/могут пересекаться.*устарела.*1.*Право писать не подтверждено2/s);
  Object.assign(plan,{reasons:['NO_FRESH_TARGETS'],target_observation:{registry_rows:0,reasons:{}}});
  await refresh();
  assert.match(dialog.textContent,/Пока нет подтверждённых обсуждений для сравнения/);
  assert.match(dialog.querySelector('.pool-target-observation').textContent,/Записей в реестре · 0/);
  assert.match(dialog.textContent,/Обсуждений для сравнения0/);
  for (const reason of ['telegram_capacity_unknown','telegram_limit_reached']) {
    Object.assign(plan,{status:'BLOCKED',reasons:[reason],target_observation:null,unique_targets:null});
    await refresh();
    assert.equal(dialog.querySelector('.pool-target-observation'),null);
    assert.doesNotMatch(dialog.textContent,/Обсуждений для сравнения0|Записей в реестре/);
  }
  assert.deepEqual(mutations(ui),[]);
  assert.deepEqual(ui.errors,[]);
});

const storyBase = '/customer/workspace/project-1/telegram/visual-stories';
const storyPhoto = id => ({id, url:storyBase + '/primary/images/' + id});
const storyAccount = (extra={}) => ({
  id:'primary', role:'PRIMARY', display_name:'Nika', username:'photo_user', about:'<script>unsafe</script>\nNotes',
  checked_at:'2026-12-22T09:00:00Z', photos:[storyPhoto('a'),storyPhoto('b')], avatar_id:'a',
  can_generate:true, can_publish:false, draft:null, history:[], ...extra,
});
const storyDraft = {...storyPhoto('draft'), photo_id:'b', fingerprint:'f'.repeat(64), status:'DRAFT', created_at:'2026-12-22T10:00:00Z'};
async function openStories(t, respond, options={}) {
  const ui = await open('/workspace', {
    query:'?project=project-1', fixture:acquisitionFixture(), ...options,
    respond:manageRespond(manageChannels(), call => {
      if (call.url.endsWith('/profile-packs')) return [];
      if (call.url.startsWith(storyBase)) return respond(call);
    }),
  });
  t.after(ui.close);
  await enterTelegram(ui);
  ui.d.querySelector('[data-v3-profile]').click();
  await flush();await flush();
  return ui;
}
function loadPreviews(ui) {
  ui.d.querySelectorAll('[data-story-preview]').forEach(img=>{
    Object.defineProperties(img,{complete:{value:true}, naturalWidth:{value:720}});
    img.dispatchEvent(new ui.w.Event('load'));
  });
}
test('photo stories preserve a per-profile gallery and require new consent at every step', async t=>{
  let current = storyAccount();
  const ui = await openStories(t, call=>{
    if (call.url === storyBase+'/generate') current = storyAccount({draft:storyDraft,can_publish:true,can_generate:false});
    if (call.url === storyBase+'/publish') current = storyAccount({
      history:[{...storyPhoto('draft'), published_at:'2026-12-22T12:00:00Z'}],
      can_generate:false, blocker:'STORY_CADENCE', next_at:'2098-12-25T10:00:00Z',
    });
    return {project_id:'project-1', profiles:[current, storyAccount({
      role:'POOL',id:'pool',display_name:'Other',photos:[{id:'c',url:storyBase+'/pool/images/c'}],avatar_id:null,
    })]};
  });
  const panel=ui.d.querySelector('[data-telegram-stories]');
  const get=s=>panel.querySelector(s);
  assert.equal(panel.querySelectorAll('.story-card').length,2);
  assert.equal(get('script'),null);
  assert.match(panel.textContent, /<script>unsafe/);
  assert.equal(get('[data-story-account="1"] .story-compose'),null);
  assert.equal(get('[data-story-account="1"] [data-avatar]'),null);
  assert.equal(get('[data-avatar]').dataset.photo, '0');
  assert.equal(mutations(ui).length,0);
  assert.ok(get('input').disabled);
  loadPreviews(ui);
  get('input').click();
  assert.equal(get('[data-story-action="generate"]').disabled,false);
  get('[data-photo="1"]').click();
  assert.equal(get('input').checked,false);
  assert.ok(get('[data-story-action="generate"]').disabled);
  assert.ok(get('.story-portrait').src.endsWith('/b'));
  loadPreviews(ui);
  get('input').click();
  get('[data-story-action="generate"]').click();
  await flush();
  assert.equal(get('input').checked,false);
  assert.ok(get('[data-story-action="publish"]').disabled);
  assert.ok(get('.story-portrait').src.endsWith('/b'));
  assert.ok(get('.story-draft').src.endsWith('/draft'));
  assert.equal(mutations(ui).length,1);
  loadPreviews(ui);
  get('input').click();
  get('[data-story-action="publish"]').click();
  await flush();
  assert.ok(get('.story-history img').src.endsWith('/draft'));
  assert.match(panel.textContent,/Story published on Telegram/);
  assert.equal(get('[data-story-action="generate"]'),null);
  assert.match(panel.textContent,/2098/);
  assert.deepEqual(mutations(ui).map(c=>[c.url,c.credentials,c.body]),[
    [storyBase+'/generate','same-origin',{profile_id:'primary',photo_id:'b',confirm_generation:true}],
    [storyBase+'/publish','same-origin',{profile_id:'primary',draft_id:'draft',fingerprint:storyDraft.fingerprint,confirm_publish:true}],
  ]);
  assert.deepEqual(ui.errors,[]);
});

test('photo stories refresh only the chosen account and explain Telegram limits in Russian', async t=>{
  const ui = await openStories(t, call=>({project_id:'project-1',profiles:[
    storyAccount(call.method==='GET'
      ? {checked_at:null,can_generate:false,photos:[],blocker:'STORY_REFRESH_REQUIRED'}
      : {can_generate:false, blocker:'STORY_WEEKLY_LIMIT', next_at:'2098-12-25T10:00:00Z'}),
  ]}),{beforeScripts:w=>w.localStorage.setItem('partizan-workspace-ui-language','ru')});
  const panel=ui.d.querySelector('[data-telegram-stories]');
  assert.equal(mutations(ui).length,0);
  assert.match(panel.textContent,/Обновить из Telegram/);
  panel.querySelector('[data-story-action="refresh"]').click();
  await flush();
  assert.match(panel.textContent,/недельный лимит историй/);
  assert.match(panel.textContent,/2098/);
  assert.ok(!panel.querySelector('[data-story-action="generate"]'));
  assert.deepEqual(mutations(ui).map(c=>[c.url,c.body]),[[storyBase+'/refresh',{profile_id:'primary'}]]);
  assert.deepEqual(ui.errors,[]);
});

test('photo stories can discard blocked drafts but never retry an uncertain publication', async t=>{
  const ui = await openStories(t, call=>({project_id:'project-1',profiles:[storyAccount({
    draft:call.method==='GET'?storyDraft:{...storyDraft,status:'UNKNOWN'},
    can_generate:false,can_publish:false,blocker:'STORY_AVATAR_CHANGED',
  })]}));
  const panel=ui.d.querySelector('[data-telegram-stories]');
  assert.ok(!panel.querySelector('input'));
  panel.querySelector('[data-story-action="discard"]').click();
  await flush();
  assert.match(panel.textContent,/Delivery is uncertain/);
  assert.ok(!panel.querySelector('[data-story-action="discard"],[data-story-action="publish"]'));
  assert.deepEqual(mutations(ui).map(c=>[c.url,c.body]),[
    [storyBase+'/discard',{profile_id:'primary',draft_id:'draft',fingerprint:storyDraft.fingerprint}],
  ]);
  assert.deepEqual(ui.errors,[]);
});

test('photo stories reject a foreign project or remote image and ignore an old response after close',async t=>{
  let resolve;
  const ui = await openStories(t,()=>new Promise(done=>{resolve=done;}));
  const modal=ui.d.getElementById('workspace-evidence-dialog');
  modal.querySelector('[data-v3-close]').click();
  resolve({project_id:'project-1',profiles:[storyAccount()]});
  await flush();
  assert.equal(modal.open,false);
  assert.doesNotMatch(modal.textContent,/Nika/);
  for (const data of [
    {project_id:'foreign',profiles:[storyAccount()]},
    {project_id:'project-1',profiles:[storyAccount({photos:[{id:'evil',url:'https://foreign.invalid/img.jpg'}]})]},
  ]) {
    ui.d.querySelector('[data-telegram-profiles]').click();await flush();
    resolve(data);await flush();
    assert.doesNotMatch(modal.textContent,/Nika/);
    assert.equal(modal.querySelector('img'),null);
    assert.ok(modal.querySelector('[data-story-action="reload"]'));
    modal.querySelector('[data-v3-close]').click();
    await flush();
  }
  assert.equal(mutations(ui).length,0);
  assert.deepEqual(ui.errors,[]);
});

test('photo stories poll in-flight requests by GET only and stop on close', async t=>{
  const queue = [];
  const states = [
    {generating:true, can_generate:false},
    {draft:{...storyDraft,status:'SENDING'},can_generate:false},
    {draft:{...storyDraft,status:'SENDING'},can_generate:false},
  ];
  const ui = await openStories(t,()=>({project_id:'project-1',profiles:[storyAccount(states.shift())]}),{
    beforeScripts:w=>{
      const schedule=w.setTimeout.bind(w);
      w.setTimeout=(fn,delay,...args)=>{
        if (delay===5000 && String(fn).includes('load(')) {queue.push(fn);return 0;}
        return schedule(fn,delay,...args);
      };
    },
  });
  const panel=ui.d.querySelector('[data-telegram-stories]');
  assert.match(panel.textContent,/Creating the photo/);
  assert.ok(!panel.querySelector('[data-story-action]'));
  await queue.shift()();
  assert.match(panel.textContent,/Waiting for Telegram/);
  assert.ok(!panel.querySelector('[data-story-action]'));
  const calls=()=>ui.calls.filter(c=>c.url===storyBase);
  assert.equal(calls().length,2);
  ui.d.querySelector('[data-v3-close]').click();
  await queue.shift()();
  assert.equal(calls().length,2);
  assert.equal(mutations(ui).length,0);
  assert.deepEqual(ui.errors,[]);
});

test('photo stories let owners dismiss an uncertain delivery only when the server permits', async t=>{
  const ui=await openStories(t,call=>({project_id:'project-1',profiles:[storyAccount({
    can_generate:false, can_publish:false, can_dismiss:call.method==='GET',
    draft:call.method==='GET'?{...storyDraft,status:'UNKNOWN'}:null,
  })]}));
  const panel=ui.d.querySelector('[data-telegram-stories]');
  assert.match(panel.textContent,/only after checking Telegram/);
  assert.equal(panel.querySelector('[data-story-action="publish"]'),null);
  panel.querySelector('[data-story-action="discard"]').click();
  await flush();
  assert.deepEqual(mutations(ui).map(c=>[c.url,c.body]),[
    [storyBase+'/discard',{profile_id:'primary',draft_id:'draft',fingerprint:storyDraft.fingerprint}],
  ]);
  assert.ok(!panel.querySelector('[data-story-action="discard"]'));
  assert.deepEqual(ui.errors,[]);
});

test('photo stories recheck state without retrying a failed publish or retaining confirmation', async t=>{
  let checks=0;
  const ui=await openStories(t,call=>{
    if(call.method==='GET') checks++;
    return {project_id:'project-1',profiles:[storyAccount({draft:storyDraft,can_generate:false,can_publish:true})]};
  },{fail:{[storyBase+'/publish']:503}});
  const panel=ui.d.querySelector('[data-telegram-stories]');
  loadPreviews(ui);
  panel.querySelector('input').click();
  panel.querySelector('[data-story-action="publish"]').click();
  await flush();
  assert.equal(checks,2);
  assert.equal(mutations(ui).length,1);
  assert.match(panel.textContent,/Delivery is uncertain/);
  assert.ok(panel.querySelector('[data-story-action="publish"]').disabled);
  assert.equal(panel.querySelector('input').checked,false);
  assert.deepEqual(ui.errors,[]);
});

test('language mismatch stays editable in waiting and never offers confirmation in either locale', async t => {
  const blocked = {...groupPreview, review_preview_only:false, review_group_reason:null,
    review_blocker_code:'TELEGRAM_LANGUAGE_MISMATCH', review_publish_allowed:false, review_edit_allowed:true};
  const ui = await reviewFixture(() => [blocked]); t.after(ui.close);
  const {d,w} = ui;
  const queue = d.getElementById('workspace-review-queue');
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  assert.match(queue.querySelector('[data-draft-state=waiting]').textContent,/Check the message language/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(queue.textContent,/Проверьте язык сообщения/);
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent,/языком обсуждения/);
  for (const id of ['confirm-label','publish','setup']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  for (const id of ['save','skip']) assert.equal(d.getElementById('community-action-'+id).hidden,false);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('Saved Telegram channels separate post, discussion, account and expiry reasons in both languages', async t => {
  const base = {title:'Reading club', handle:'reading_club', community_url:'https://t.me/reading_club',
    audience_decision:'CONFIRMED', snapshot_state:'CHECKED', last_post_url:'https://t.me/reading_club/17',
    write_access_state:'RECHECK_REQUIRED', write_access_checked_at:'2026-12-22T10:20:00Z'};
  const rows = [
    {...base, community_id:'discussion', channel_reason:'NO_DISCUSSION'},
    {...base, community_id:'post', channel_reason:'POST_NO_DISCUSSION'},
    {...base, community_id:'expired', channel_reason:'ACCESS_EXPIRED'},
    {...base, community_id:'restricted', channel_reason:'ACCOUNT_RESTRICTED', write_access_state:'BLOCKED'},
    {...base, community_id:'unverified', channel_reason:'COMMUNITY_UNAVAILABLE', audience_decision:'UNKNOWN'},
    {...base, community_id:'outdated', channel_reason:'POST_OUTDATED', write_access_state:'READY'},
    {...base, community_id:'untrusted', channel_reason:'<script>PRIVATE_DETAILS</script>'},
  ];
  const ui = await open('/workspace',{query:'?project=project-1',
    respond:call => call.url.endsWith('/telegram-communities') ? rows : undefined,
  }); t.after(ui.close);
  const {d,w} = ui;
  const panel = d.getElementById('tg-saved-list');
  const reason = id => panel.querySelector('[data-community-id="' + id + '"] .tg-community-write-access').textContent;
  assert.match(reason('discussion'),/no linked discussion/);
  assert.match(reason('post'),/checked post/);
  assert.match(reason('expired'),/access check has expired/);
  assert.match(reason('restricted'),/restricted this account/);
  assert.match(reason('unverified'),/could not open the community/);
  assert.match(reason('outdated'),/over 14 days old or its date is invalid/);
  assert.doesNotMatch(panel.innerHTML,/PRIVATE_DETAILS/);
  assert.equal(panel.querySelector('.tg-community-post a'),null);
  const picker = d.getElementById('partizan-ui-language');
  picker.value='ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(reason('discussion'),/не было связанного обсуждения/);
  assert.match(reason('post'),/нет доступной ветки комментариев/);
  assert.match(reason('expired'),/Истёк срок проверки прав/);
  assert.match(reason('restricted'),/ограничил этот аккаунт/);
  assert.match(reason('unverified'),/не смог открыть сообщество/);
  assert.match(reason('outdated'),/больше 14 дней или его дата некорректна/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('Search separates eligible posts and conversations from pending comments and channel checks', async t => {
  const activity=activityExample();
  const result={completed_at:activity.last_success_at, draftable_targets:1,
    access:{checked:2, ready:2, join_required:0, excluded:0, blocked:0, check_failed:0, other:0},
    new_comment_channels:{since:'2026-12-22T06:00:00Z',count:2},
    target_selection:{total:9, partial:false, draftable_channels:0, draftable_groups:1, targets:[
      {handle:'reading_club',mode:'GROUP_REPLY',access:'READY',reason:'ELIGIBLE'},
      {handle:'lost_post',mode:'CHANNEL_COMMENT',access:'READY',reason:'PENDING',comment_review:'ARCHIVED_ACCESS_REPLACED'},
      {handle:'old_sender',mode:'CHANNEL_COMMENT',access:'READY',reason:'PENDING',comment_review:'ARCHIVED_ACCOUNT'},
      {handle:'wrong_language',mode:'CHANNEL_COMMENT',access:'READY',reason:'TARGET_LANGUAGE_MISMATCH'},
      {handle:'reading_channel',mode:'CHANNEL_COMMENT',access:'READY',reason:'PENDING'},
      {handle:'changed_post',mode:'CHANNEL_COMMENT',access:'READY',reason:'PENDING',comment_review:'ARCHIVED_POST_CHANGED'},
      {handle:'same_post',mode:'CHANNEL_COMMENT',access:'READY',reason:'PENDING',comment_review:'RESTORED'},
      {handle:'closed_channel',mode:'CHANNEL_COMMENT',access:'NOT_CHECKED',reason:'TARGET_UNVERIFIED',channel_reason:'NO_DISCUSSION'},
      {handle:'other_channel',mode:'CHANNEL_COMMENT',access:'NOT_CHECKED',reason:'TARGET_UNVERIFIED',channel_reason:'<PRIVATE>'},
    ]}};
  const ui = await open('/workspace', {query:'?project=project-1',fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? {activity,stages:[],latest_search:result} : undefined,
  });t.after(ui.close);
  const {w,d}=ui;
  const counts=d.querySelector('[data-latest-search-targets]');
  const list=d.querySelector('[data-target-selection]');
  assert.match(counts.textContent,/Channel posts · 0. Group conversations · 1/);
  assert.match(counts.textContent,/New channels with a post eligible for a comment since .*09:00 MSK · 2/);
  assert.match(list.textContent,/@reading_channel.*already awaiting a decision/s);
  assert.match(list.textContent,/@lost_post.*A channel check replaced the post access check/s);
  assert.match(list.textContent,/@old_sender.*original Telegram account/s);
  assert.match(list.textContent,/@changed_post.*The post changed/s);
  assert.match(list.textContent,/@same_post.*returned to review/s);
  assert.match(list.textContent,/@wrong_language.*Language is unknown/s);
  assert.match(list.textContent,/@closed_channel.*no linked discussion/s);
  assert.doesNotMatch(list.textContent,/PRIVATE|NO_DISCUSSION/);
  const picker=d.getElementById('partizan-ui-language');
  picker.value='ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(counts.textContent,/Посты каналов · 0. Обсуждения в группах · 1/);
  assert.match(counts.textContent,/Новые каналы с доступными комментариями с .*09:00 МСК · 2/);
  assert.match(list.textContent,/@reading_channel.*уже ожидал решения/s);
  assert.match(list.textContent,/@lost_post.*проверка канала заменила проверку прав/s);
  assert.match(list.textContent,/@old_sender.*исходный аккаунт Telegram/s);
  assert.match(list.textContent,/@changed_post.*Пост изменился/s);
  assert.match(list.textContent,/@same_post.*вернулся на согласование/s);
  assert.match(list.textContent,/@wrong_language.*Язык текста не определён/s);
  assert.match(list.textContent,/@closed_channel.*не было связанного обсуждения/s);
  assert.equal(list.querySelector('a,button'),null);
  assert.deepEqual(mutations(ui),[]);assert.deepEqual(ui.errors,[]);
});

test('A restored group draft is identified and still needs confirmation', async t => {
  const ui = await reviewFixture(() => [{...reviewComment, action_type:'STANDALONE_POST',
    review_only:true, review_restored:true, target_url:'https://t.me/sample_space'}]);
  t.after(ui.close);
  const {d,w} = ui;
  const queue = d.getElementById('workspace-review-queue');
  assert.match(queue.textContent, /Restored · confirm again/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value='ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(queue.textContent, /Из прошлого плана · подтвердите заново/);
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent, /Текст для группы вернулся/);
  assert.equal(d.getElementById('community-action-confirm').checked, false);
  assert.equal(d.getElementById('community-action-publish').disabled, true);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

test('A restored channel comment requires fresh confirmation and a lost check blocks it again', async t => {
  let actions=[{...reviewComment,review_restored:true}];
  const ui=await reviewFixture(()=>actions);t.after(ui.close);
  const {d,w}=ui;
  const queue=d.getElementById('workspace-review-queue');
  assert.match(queue.textContent,/Restored · confirm again/);
  const picker=d.getElementById('partizan-ui-language');
  picker.value='ru';picker.dispatchEvent(new w.Event('change',{bubbles:true}));await flush();
  assert.match(queue.textContent,/Из прошлого плана · подтвердите заново/);
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent,/заново подтвердите отправку/);
  const confirm=d.getElementById('community-action-confirm'), publish=d.getElementById('community-action-publish');
  assert.equal(confirm.checked,false);
  assert.equal(publish.disabled,true);
  confirm.click();
  actions=[{...actions[0],review_publish_allowed:false,review_blocker_code:'TELEGRAM_COMMENT_RECHECK'}];
  newReviewCheck(w,'2026-11-26T10:25:00Z');await flush();await flush();
  assert.equal(confirm.checked,false);
  assert.equal(publish.hidden,true);
  assert.match(queue.textContent,/Комментарий ждёт повторной проверки/);
  d.getElementById('community-action-close').click();
  queue.querySelector('button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent,/заново проверить пост и права/);
  assert.equal(publish.hidden,true);
  assert.deepEqual(mutations(ui),[]);assert.deepEqual(ui.errors,[]);
});

test('Telegram search shows catalog and web gates for missing formats in both locales', async t => {
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(), respond:call => {
    if (call.url.endsWith('/telegram-discovery')) return {
      activity:activityExample(), last_run_complete:true, stages:[
        {stage:'catalog', label:'Public catalog', status:'DEFERRED_COOLDOWN', source:'TGStat public catalog',
          detail:'The latest valid catalog check found only saved communities'},
        {stage:'paid', label:'Optional web search', status:'BLOCKED',
          detail:'Telegram must complete a search for the missing format with no match'},
      ],
    };
  }}); t.after(ui.close);
  const {d,w} = ui;
  const copy = () => d.querySelector('.tg-discovery-list').textContent;
  assert.match(copy(), /latest valid catalog check/);
  assert.match(copy(), /missing format with no match/);
  assert.doesNotMatch(copy(), /Not needed/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change', {bubbles:true})); await flush();
  assert.match(copy(), /Использована недавняя проверка каталога/);
  assert.match(copy(), /поиск нужного формата/);
  assert.doesNotMatch(copy(), /Не требуется|Not needed|missing format/);
  assert.deepEqual(ui.errors, []);
});

test('TGStat names the response and distinguishes the Partizan minimum from a longer wait', async t => {
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(), respond:call => {
    if (call.url.endsWith('/telegram-discovery')) return {
      activity:activityExample(), last_run_complete:true, stages:[
        {stage:'catalog', label:'Public catalog', status:'BLOCKED', source:'TGStat public catalog',
          catalog_wait:'PARTIZAN_24H', next_attempt_at:'2030-12-24T08:00:00Z',
          detail:'TGStat denied access to the catalog (HTTP 403).'},
        {stage:'catalog', label:'Public catalog', status:'DEFERRED_COOLDOWN',
          catalog_wait:'RETRY_AFTER', next_attempt_at:'2030-12-25T08:00:00Z',
          detail:'No new request. TGStat previously limited the request rate (HTTP 429).'},
        {stage:'catalog', label:'Public catalog', status:'FAILED_RETRYABLE',
          detail:'The TGStat catalog was unavailable (HTTP 503).'},
        {stage:'paid', label:'Optional web search', status:'SKIPPED_DISABLED',
          detail:'Paid search is off. Telegram and TGStat checks are also incomplete.'},
      ],
    };
  }}); t.after(ui.close);
  const {d,w} = ui;
  const copy = () => d.querySelector('.tg-discovery-list').textContent;
  assert.match(copy(), /denied access.*403.*Partizan checks once every 24 hours/);
  assert.match(copy(), /No new request.*429.*TGStat requested a longer wait/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(copy(), /отказал в доступе.*403.*раз в 24 часа/);
  assert.match(copy(), /Повторного запроса не было.*429.*подождать дольше суток/);
  assert.match(copy(), /недоступен.*503/);
  assert.match(copy(), /Платный поиск выключен. Проверки Telegram и TGStat также не завершены/);
  assert.doesNotMatch(copy(), /No new request|incomplete|unavailable/);
  assert.deepEqual(mutations(ui), []); assert.deepEqual(ui.errors, []);
});

function firstSearchFixture() {
  const data = acquisitionFixture();
  data.project.understanding_confirmed = true;
  data.autopilot = {...data.autopilot, autopilot_status:'RESEARCHING', paid_customers:0,
    growth_balance:{...data.autopilot.growth_balance, acquisition_spend_usd:0, funded_usd:0, available_usd:0, used_usd:0, reserved_usd:0}};
  data.performance.all_time_spent_usd = 0;
  for (const p of Object.values(data.performance.periods)) {
    p.publication_count = 0; p.publications = []; p.acquisition.count = 0;
  }
  return data;
}

async function openFirstSearch(t, data, respond) {
  let tick;
  const ui = await open('/workspace', {
    query:'?project=project-1', fixture:data,
    beforeScripts(w) {
      const original = w.setTimeout.bind(w);
      w.setTimeout = (fn, ms, ...args) => {
        if (ms === 5000) { tick = fn; return 99999; }
        return original(fn, ms, ...args);
      };
    },
    respond(call) {
      if (call.url.endsWith('/telegram-discovery')) return {status:'NOT_RUN', activity:{state:'RESEARCH_ONLY'}};
      if (call.url.endsWith('/channels')) return channels.map(c => ({...c, experiment_count:0}));
      const result = respond(call);
      if (result !== undefined) return result;
      if (call.url.endsWith('/product')) return {product:{...productCard,status:'CONFIRMED'}, product_revision_id:'v2', dependent_research_status:'REFRESH_REQUIRED'};
    },
  });
  t.after(ui.close);
  const panel = ui.d.getElementById('workspace-first-launch');
  assert.equal(panel.hidden, false);
  return {...ui, panel, search: () => panel.querySelector('[data-launch-action="research"]'),
    poll: async () => {const fn = tick; tick = null; assert.ok(fn); await fn(); await flush();}};
}

test('revised product launches one free search from Overview and shows its current empty result', async t => {
  const data = firstSearchFixture();
  let release, stage = 'AUDIENCE';
  const ui = await openFirstSearch(t, data, call => {
    if (call.url.endsWith('/preview-research')) return new Promise(resolve => {release = resolve;});
    if (call.url.endsWith('/preview-status')) return {stage};
  });
  assert.equal(mutations(ui).length, 0);
  assert.match(ui.search().textContent, /Find the first opportunity/);
  ui.search().click();
  ui.d.getElementById('activation-primary').click();
  ui.d.getElementById('research-button').click();
  await flush();
  assert.deepEqual(mutations(ui).map(c => c.url), ['/customer/workspace/project-1/preview-research']);
  assert.ok(ui.panel.querySelector('progress'));
  assert.equal(ui.search(), null);
  await ui.poll();
  assert.match(ui.panel.textContent, /Preparing audience segments/);
  stage = 'SEARCH';
  await ui.poll();
  assert.match(ui.panel.textContent, /Searching public sources/);
  data.preview_product_revision_id = 'v2';
  data.preview_research_status = 'NEEDS_MORE_RESEARCH';
  release({research_status:'NEEDS_MORE_RESEARCH'});
  await flush(); await flush();
  assert.match(ui.panel.textContent, /Search complete/);
  assert.doesNotMatch(ui.panel.textContent, /earlier product|Update the research/);
  assert.match(ui.search().textContent, /Continue research/);
  assert.equal(ui.search().disabled, false);
  assert.equal(ui.d.getElementById('activation-primary').textContent, 'Keep researching →');
  assert.equal(mutations(ui).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('a running first search survives a reload and shows the fresh lead without a new POST', async t => {
  const data = firstSearchFixture();
  data.preview_stage = 'SEARCH';
  const ui = await openFirstSearch(t, data, call => {
    if (call.url.endsWith('/preview-status')) {
      data.preview_stage = 'IDLE';
      data.preview_product_revision_id = 'v2';
      data.preview_research_status = 'FOUND';
      data.preview_opportunity = {title:'A new public lead', surface:'COMMUNITY', url:'https://t.me/fiction_group',
        rationale:'Public book discussions', recommended_action:'Read the rules', estimated_cost_max_usd:0,
        provenance:[{title:'Public discussion',url:'https://t.me/fiction_group/12'}]};
      return {stage:'IDLE'};
    }
  });
  assert.match(ui.panel.textContent, /Searching public sources/);
  assert.equal(ui.search(), null);
  const lang = ui.d.getElementById('partizan-ui-language');
  lang.value = 'ru';
  lang.dispatchEvent(new ui.w.Event('change', {bubbles:true}));
  await flush();
  assert.match(ui.panel.textContent, /Ищем площадки в открытых источниках/);
  await ui.poll();
  assert.match(ui.panel.textContent, /A new public lead/);
  assert.doesNotMatch(ui.panel.textContent, /Обновите исследование/);
  assert.equal(mutations(ui).length, 0);
  assert.equal(ui.calls.filter(c => c.url.endsWith('/preview-status')).length, 1);
  assert.deepEqual(ui.errors, []);
});

test('failed preview status offers a read-only check, with no resubmission', async t => {
  const data = firstSearchFixture();
  data.preview_stage = 'AUDIENCE';
  const ui = await openFirstSearch(t, data, call => {
    if (call.url.endsWith('/preview-status')) return {};
  });
  await ui.poll();
  assert.match(ui.panel.textContent, /Search status unavailable/);
  assert.equal(ui.search().textContent, 'Check status');
  data.preview_stage = 'IDLE';
  data.preview_product_revision_id = 'v2';
  data.preview_research_status = 'UNAVAILABLE';
  ui.search().click(); await flush(); await flush();
  assert.match(ui.panel.textContent, /public sources were unavailable/i);
  assert.equal(mutations(ui).length, 0);
  assert.deepEqual(ui.errors, []);
});

test('a newly confirmed product offers first research without automatically launching it', async t => {
  const data = firstSearchFixture();
  data.project.understanding_confirmed = false;
  const ui = await openFirstSearch(t, data, call => {
    if (call.url.endsWith('/product') && !data.project.understanding_confirmed) {
      return {product:null, pending:productDraft, voice:{versions:[]}};
    }
    if (call.url.endsWith('/product/confirm')) {
      data.project.understanding_confirmed = true;
      return {facts_changed:false};
    }
  });
  assert.equal(ui.search(), null);
  ui.d.getElementById('activation-review-product').click();
  submit(ui, 'product-rescan-form');
  await flush(); await flush();
  assert.match(ui.search()?.textContent || '', /Find the first opportunity/);
  assert.deepEqual(mutations(ui).map(c => c.url), ['/customer/account/projects/project-1/product/confirm']);
  assert.deepEqual(ui.errors, []);
});

test('Similar Telegram channels report queued leads and actual requests separately from search phrases', async t => {
  const activity = activityExample();
  const similar = {stage:'native', status:'STAGED_UNVERIFIED', label:'Similar Telegram channels', source:'Telegram',
    detail:'Similar channels are waiting for audience and access checks', candidate_count:2, recommendation_requested:true,
    search_query:'@private_seed', candidate_handles:['private_handle']};
  const unresolved = {...similar, status:'COMPLETED', detail:'The original channel could not be verified',
    candidate_count:0, recommendation_requested:false};
  const phrase = {stage:'native', status:'NO_FIT', label:'Telegram search', source:'Telegram', search_query:'book clubs',
    detail:'No community passed the relevance checks', candidate_count:0};
  const data = {activity, stages:[unresolved], last_run_at:activity.last_success_at, last_run_complete:true,
    last_telegram_query:{started_at:'2026-12-21T10:00:00Z', stages:[phrase]},
    last_similar_channels:{started_at:'2026-12-22T08:00:00Z', stages:[similar]}};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const detail = d.querySelector('.discovery-source-details');
  assert.equal(detail.querySelectorAll('.tg-discovery-row').length,3);
  assert.match(detail.textContent,/No recommendation request sent.*book clubs.*Recommendations requested.*Channels queued for verification · 2/s);
  assert.doesNotMatch(detail.textContent,/private_seed|private_handle|Candidates after filtering/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(detail.textContent,/Похожие каналы Telegram.*Запрос рекомендаций не отправляли.*book clubs.*Рекомендации запрошены.*Каналов в очереди на проверку · 2/s);
  assert.doesNotMatch(detail.textContent,/Similar Telegram|original channel|waiting for audience|private_/);
  data.stages = [similar]; data.last_run_at = data.last_similar_channels.started_at;
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(detail.querySelectorAll('.tg-discovery-row').length,2);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('SearXNG in Activity shows one dated attempt, separate cooldowns and no fabricated zeros', async t => {
  const activity = activityExample();
  const web = {status:'STAGED_UNVERIFIED', attempted:true, engine:'duckduckgo', language:'ru', surface:'CHANNEL',
    recorded_at:'2026-12-22T08:00:00Z', staged_count:2, found_count:9, query:'private phrase'};
  const registry = {stage:'registry', status:'COMPLETED', label:'Saved communities', candidate_count:12,
    detail:'Saved communities checked', searxng:web};
  const paid = {stage:'paid', status:'BLOCKED', label:'Optional web search', candidate_count:0,
    detail:'Paid search is on hold until the free web search completes'};
  const data = {activity, stages:[registry,paid], last_run_at:activity.last_success_at, last_run_complete:true,
    additional_community_search:{started_at:web.recorded_at,stages:[registry]},last_searxng:web};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const detail = d.querySelector('.discovery-source-details');
  const rows = () => [...detail.querySelectorAll('[data-searxng]')].map(el => el.textContent);
  assert.equal(rows().length,1);
  assert.match(rows()[0],/SearXNG.*Search completed.*11:00 MSK.*DuckDuckGo.*Public addresses found · 9.*Queued for verification · 2/s);
  assert.doesNotMatch(detail.textContent,/private phrase/);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(rows()[0],/Новые адреса ждут проверки в Telegram.*11:00 МСК.*Добавлено для проверки · 2/s);
  assert.match(detail.textContent,/Платный поиск отложен до завершения бесплатного веб-поиска/);
  data.additional_community_search = null;
  data.stages = [{...registry,searxng:{status:'NOT_DUE',attempted:false,recorded_at:'2026-12-22T08:05:00Z',
    next_attempt_at:'2099-12-22T09:00:00Z'}}];
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(rows().length,2);
  assert.match(rows()[0],/Запрос не отправляли.*Следующий запрос возможен после/s);
  assert.match(rows()[1],/Найдено публичных адресов · 9/);
  data.stages = [{...registry,searxng:{...web, status:'ENGINE_UNAVAILABLE', staged_count:0, found_count:0}}];
  data.last_searxng = null;
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(rows().length,1); assert.match(rows()[0],/Поисковая система недоступна/);
  assert.doesNotMatch(rows()[0],/Найдено публичных адресов|Добавлено для проверки/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('SearXNG request history keeps the failed attempt, raw counts and safe per-result decisions across refreshes', async t => {
  const success = {
    attempted:true, started_at:'2026-12-25T10:51:59Z', recorded_at:'2026-12-25T10:52:00Z',
    status:'RESERVED', http_status:200, engine:'bing', query_kind:'WEB', language:'en', surface:'CHANNEL',
    query:'"Books" "telegram community"', result_count:5, found_count:2, reserved_count:1, reserve_size:8,
    rows:[
      {rank:1,reason:'RESERVED',url:'https://t.me/s/books_club/432',title:'private_value'},
      {rank:1,reason:'KNOWN',url:'https://t.me/books_news'},
      {rank:2,reason:'DUPLICATE',url:'https://t.me/books_news'},
      {rank:3,reason:'PRIVATE',url:'https://t.me/+private_value'},
      {rank:4,reason:'BOT',url:'https://t.me/private_value'},
      {rank:5,reason:'NO_PUBLIC_LINK',content:'private_value'},
    ],
  };
  const failure = {
    attempted:true, started_at:'2026-12-25T09:21:59Z', recorded_at:'2026-12-25T09:22:01Z',
    status:'ENGINE_BLOCKED', detail:'CAPTCHA', http_status:200, engine:'duckduckgo', language:'ru',
    surface:'CHANNEL', query_kind:'CHANNEL', query:'site:t.me "Книги" канал',
    engine_retry_at:'2026-12-27T09:22:01Z', next_attempt_at:'2026-12-25T10:51:59Z',
    found_count:0, reserved_count:0, result_count:0, rows:success.rows,
  };
  const fail = {};
  const data = {activity:{...activityExample(),as_of:'2026-12-28T00:00:00Z'}, stages:[],
    last_searxng:success, searxng_history:[success, failure]};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(), fail,
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const history = () => d.querySelector('.discovery-source-details [data-searxng-history]');
  const attempts = () => [...history().querySelectorAll('[data-searxng-attempt]')];
  assert.equal(history().open,false);
  assert.match(history().textContent,/SearXNG request history · 2.*13:51 MSK.*Bing.*12:21 MSK.*DuckDuckGo/s);
  assert.equal(history().querySelector('li'),null);
  history().open = true;
  attempts().forEach(item => { item.open = true; });
  await flush();
  const [last, first] = attempts();
  assert.match(last.textContent,/"Books" "telegram community".*SearXNG HTTP 200.*Results before filtering · 5.*Public addresses found · 2.*Added to reserve · 1/s);
  assert.equal(last.querySelectorAll('li').length,6);
  assert.match(last.textContent,/#1 · https:\/\/t.me\/s\/books_club\/432 · Added to reserve.*#1 · https:\/\/t.me\/books_news · Already in the registry.*Repeated address.*Private link.*Bot link.*No public Telegram link/s);
  assert.match(first.textContent,/site:t.me "Книги" канал.*ENGINE_BLOCKED.*SearXNG HTTP 200.*DuckDuckGo · CAPTCHA.*Engine pause until.*12:22 MSK.*Earliest next attempt.*13:51 MSK/s);
  assert.doesNotMatch(first.textContent,/Results before filtering|Public addresses found|Added to reserve|books_news/);
  assert.doesNotMatch(history().textContent,/private_value/);
  assert.equal(history().querySelector('a,img,script,button'),null);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.ok(history().open && attempts().every(item => item.open));
  assert.match(history().textContent,/История запросов SearXNG.*13:51 МСК.*Результатов до отбора · 5.*Уже в базе.*Повтор адреса.*Пауза поисковика до/s);
  success.query = '"Books" "t.me" "events"';
  data.searxng_history.unshift({...failure,started_at:'2026-12-25T12:25:00Z',recorded_at:'2026-12-25T12:25:01Z',
    status:'RATE_LIMITED',http_status:429,service_retry_at:'2026-12-26T12:25:01Z',next_attempt_at:'2026-12-26T12:25:01Z'});
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.deepEqual(attempts().map(item => item.open),[false,true,true]);
  assert.match(attempts()[1].textContent,/"Books" "t\.me" "events"/);
  attempts()[0].open = true; await flush();
  assert.match(attempts()[0].textContent,/SearXNG HTTP 429.*Пауза всего сервиса SearXNG до.*15:25 МСК/s);
  assert.doesNotMatch(attempts()[0].textContent,/Пауза поисковика|CAPTCHA|Результатов до отбора/);
  fail['/customer/workspace/project-1/telegram-discovery'] = 403;
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(history(),null);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('SearXNG request history distinguishes empty, filtered and missing responses and rejects unsafe data', async t => {
  const attempt = (hour, extra) => {
    const at = '2026-12-24T' + hour + ':00:00Z';
    return {started_at:at, recorded_at:at, attempted:true, engine:'bing', query_kind:'POSTS', language:'en',
      surface:'CHANNEL', status:'NO_PUBLIC_LINKS', found_count:0, reserved_count:0, reserve_size:0, ...extra};
  };
  const data = {activity:{...activityExample(),as_of:'2026-12-25T00:00:00Z'}, stages:[], searxng_history:[
    attempt(18,{result_count:0, rows:[], query:'site:t.me/s/ "Books"'}),
    attempt(16,{result_count:2, rows:[{rank:1,reason:'SERVICE'},{rank:2,reason:'NOT_TELEGRAM'}]}),
    attempt(14,{query:'<img src=private_value>',rows:[{rank:1,reason:'RESERVED',url:'https://t.me/private_value'}]}),
    attempt(12,{result_count:200, truncated:true, rows:[
      {rank:1,reason:'LIMIT',url:'https://t.me/books?token=private_value'},
      {rank:2,reason:'DUPLICATE',url:'https://t.me/s/share/123'},
      {rank:3,reason:'constructor'},{rank:4,reason:'<img src=private_value>'},
      {rank:5,reason:'PRIVATE',url:'https://t.me/private_value'},
      {rank:110,reason:'LIMIT',url:'https://t.me/private_value'},
    ]}),
    attempt(10,{status:'constructor'}), attempt(11,{attempted:false}), attempt(12,{}),
    attempt(13,{status:'NOT_DUE'}), attempt(14,{recorded_at:'2099-12-22T09:00:00Z'}),
  ]};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const history = ui.d.querySelector('[data-searxng-history]');
  history.open = true;
  const attempts = [...history.querySelectorAll('[data-searxng-attempt]')];
  assert.equal(attempts.length,4);
  attempts.forEach(item => { item.open = true; });
  await flush();
  assert.match(attempts[0].textContent,/site:t.me\/s\/ "Books".*Results before filtering · 0/s);
  assert.match(attempts[1].textContent,/Results before filtering · 2.*Public addresses found · 0.*Service page.*Outside Telegram/s);
  assert.match(attempts[2].textContent,/Query unavailable.*Original result count unavailable/s);
  assert.match(attempts[3].textContent,/Only part of the results is shown.*Search limit reached/s);
  assert.doesNotMatch(history.textContent,/private_value|constructor|t.me\/s\/share|#110|No Telegram discovery run/);
  assert.equal(history.querySelector('a,img,script,button'),null);
  data.searxng_history = undefined;
  ui.w.dispatchEvent(new ui.w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(ui.d.querySelector('[data-searxng-history]'),null);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('SearXNG plan keeps channel collection separate from daily stock and previous requests', async t => {
  const data = {activity:activityExample(), stages:[{
    stage:'paid', label:'Optional web search', status:'SKIPPED_DISABLED', detail:'Optional paid research is turned off',
  }], searxng_plan:{collection:'QUEUED', verification:'ENOUGH_TARGETS', formats:['CHANNEL'],
    daily:2, channels:0, groups:3, reserve_size:4, query:'private_value'}};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const details = d.querySelector('.discovery-source-details');
  const plan = () => details.querySelector('[data-searxng-plan]').textContent;
  assert.match(plan(),/Current plan.*In reserve now · 4 \/ 50.*Collect addresses · Channels · Eligible/s);
  assert.match(plan(),/Telegram checks.*Enough targets for the day.*Channels 0 · Groups 3.*Daily publication limit 2/s);
  assert.match(details.textContent,/Paid web search.*Off/s);
  assert.doesNotMatch(details.textContent,/private_value|Request attempted|Last SearXNG request/);
  assert.equal(details.querySelector('[data-searxng]'),null);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(plan(),/Текущий план.*Сбор адресов · Каналы · Проект может.*Передача на проверку.*Площадок на день достаточно/s);
  assert.match(plan(),/Каналы 0 · Группы 3 · Лимит публикаций в день 2/);
  assert.match(details.textContent,/Платный веб-поиск.*Выключено/s);
  data.searxng_plan = {collection:'WAITING', collection_after:'2099-12-25T07:00:00Z',
    verification:'WAITING', verification_after:'2099-12-25T10:00:00Z', formats:['GROUP']};
  data.last_searxng = {status:'TIMEOUT', attempted:true, recorded_at:'2026-12-23T07:00:00Z',
    engine:'bing', language:'ru', surface:'CHANNEL'};
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.match(plan(),/Сбор адресов · Группы.*10:00 МСК.*Передача на проверку.*13:00 МСК/s);
  assert.doesNotMatch(plan(),/Каналы 0|Сейчас в резерве|Лимит публикаций|Истекло время/);
  assert.equal(details.querySelectorAll('[data-searxng]').length,1);
  assert.match(details.textContent,/Последний запрос в SearXNG.*Время ожидания ответа истекло/s);
  data.searxng_plan = {collection:'PAUSED', verification:'PAUSED'};
  data.searxng_summary = {reserve_size:7};
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.match(plan(),/На паузе/);
  assert.match(details.textContent,/В резерве по последним данным · 7 \/ 50/);
  assert.doesNotMatch(details.textContent,/Сейчас в резерве/);
  data.searxng_plan = {collection:'RESERVE_FULL', verification:'QUEUED', reserve_size:50};
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.match(plan(),/Сейчас в резерве · 50 \/ 50/);
  assert.doesNotMatch(details.textContent,/В резерве по последним данным|7 \/ 50/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('SearXNG plan can explain a missing first search without inventing counts or attempts', async t => {
  const data = {activity:activityExample(), stages:[], searxng_plan:{collection:'AWAITING_SCAN', verification:'AWAITING_SCAN'}};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const details = d.querySelector('.discovery-source-details');
  const plan = () => details.querySelector('[data-searxng-plan]');
  assert.match(plan().textContent,/Waiting for a Telegram scan/);
  assert.doesNotMatch(details.textContent,/In reserve now|Channels 0|Groups 0|Last SearXNG request|Not started/);
  const refresh = async (collection, verification) => {
    data.searxng_plan = {collection, verification, formats:['CHANNEL','private_value','GROUP'], reserve_size:-1};
    w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  };
  await refresh('RESERVE_FULL','PENDING_CHECKS');
  assert.match(plan().textContent,/Channels, Groups.*address reserve is full.*Waiting for earlier checks/s);
  assert.doesNotMatch(plan().textContent,/private_value|In reserve now/);
  await refresh('NO_QUERY','RESERVE_EMPTY');
  assert.match(plan().textContent,/No suitable search terms.*No addresses in reserve/s);
  for (const [gate, message] of [['DISABLED', 'Web search is off'], ['PAUSED', 'On hold'],
    ['STALE_SCAN', 'scan is out of date'], ['UNAVAILABLE', 'Could not confirm eligibility']]) {
    await refresh(gate, gate);
    assert.ok(plan().textContent.includes(message));
    assert.doesNotMatch(plan().textContent,/Channels, Groups|Request attempted/);
  }
  await refresh('constructor','private_value');
  assert.equal(plan(),null);
  assert.doesNotMatch(details.textContent,/private_value|constructor/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('SearXNG worker in Activity distinguishes reserve, queued addresses and errors by search type', async t => {
  const last = {status:'RESERVED',attempted:true,engine:'bing',language:'en',surface:'CHANNEL',query_kind:'POSTS',
    recorded_at:'2026-12-22T08:00:00Z',found_count:20,reserved_count:12,reserve_size:20,query:'private_value'};
  const release = {status:'RELEASED',attempted:false,staged_count:2,reserve_size:18,recorded_at:last.recorded_at};
  const stats = {
    POSTS:{attempts:5,completed:4,errors:1,reserved:20,released:2,term:'private_value'},
    GROUP:{attempts:3,completed:0,errors:3,reserved:0,released:0},
    RELATED:{attempts:2,completed:1,errors:1,reserved:1,released:3},
    private_value:{attempts:3,completed:3,errors:0,reserved:12,released:0},
  };
  const data = {activity:activityExample(), stages:[],last_searxng:last, searxng_summary:{
    reserve_size:18,last_release:release,stats_since:'2026-12-20T07:00:00Z',stats,reserve:['private_value'],
    tavily:{reserved:5,released:2,in_reserve:3,discovery_batch:'private_value'}}};
  const ui = await open('/workspace', {query:'?project=project-1', fixture:acquisitionFixture(),
    respond:call => call.url.endsWith('/telegram-discovery') ? data : undefined});
  t.after(ui.close);
  const {d,w} = ui;
  const details = d.querySelector('.discovery-source-details');
  const summary = () => details.querySelector('[data-searxng-summary]');
  const checks = () => [...details.querySelectorAll('[data-searxng]')].map(el=>el.textContent);
  assert.equal(checks().length,2);
  assert.match(checks()[0],/Bing.*EN.*Channels.*Posts.*Public addresses found · 20.*Added to reserve · 12/s);
  assert.match(checks()[1],/From reserve.*Queued for verification · 2.*Remaining at that time · 18/s);
  assert.doesNotMatch(details.textContent,/private_value|Not started|No Telegram discovery run|Related topics/);
  assert.match(summary().textContent,/In reserve now · 18 \/ 50.*Since.*10:00 MSK/s);
  assert.equal(summary().querySelectorAll('tbody tr').length,2);
  assert.match(summary().textContent,/Groups.*0 \/ 3.*Incomplete · 3.*—.*—.*Posts.*4 \/ 5.*Incomplete · 1.*20.*2/s);
  assert.match(summary().textContent,/Web reserve.*Tavily.*Saved 5.*In reserve 3.*Queued 2/s);
  const picker = d.getElementById('partizan-ui-language');
  picker.value = 'ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(checks()[0],/Публикации.*Найдено публичных адресов · 20.*Добавлено в резерв · 12/s);
  assert.match(checks()[1],/Из резерва.*Добавлено для проверки · 2/s);
  assert.match(summary().textContent,/Сейчас в резерве · 18 \/ 50.*10:00 МСК.*В резерв.*На проверку.*Группы.*Публикации/s);
  assert.match(summary().textContent,/Веб-резерв.*Tavily.*Сохранено 5.*В резерве 3.*На проверку 2/s);
  data.searxng_summary.tavily = {reserved:5,released:6,in_reserve:3};
  data.stages = [{stage:'registry', status:'COMPLETED', label:'Saved communities',searxng:release}];
  data.last_searxng = {...last,status:'ENGINE_RATE_LIMITED',engine_retry_at:'2099-12-22T09:00:00Z'};
  w.dispatchEvent(new w.PopStateEvent('popstate')); await flush(); await flush();
  assert.equal(checks().length,2);
  assert.match(checks()[1],/Поисковая система ограничила частоту запросов.*Пауза поисковой системы до.*12:00 МСК/s);
  assert.doesNotMatch(checks()[1],/Найдено публичных адресов|Добавлено в резерв/);
  assert.doesNotMatch(summary().textContent,/Tavily|private_value/);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

const groupDelivery = {
  ...reviewComment, action_type:'STANDALONE_POST', target_url:'https://t.me/studio_one',
  review_destination_title:'Design studio', prepared_at:'2026-12-28T20:27:21Z',
};
test('Telegram group delivery distinguishes lookalike names, cooldown, paid chat and safe draft controls', async t => {
  let actions = [
    {...groupDelivery, action_id:'recent', last_group_publication_at:'2026-12-28T20:22:13Z',
      delivery_status:'COOLDOWN', delivery_retry_at:'2026-12-31T20:22:13Z', review_publish_allowed:false},
    {...groupDelivery, action_id:'paid', target_url:'https://t.me/studio_two/162', action_type:'REPLY',
      delivery_status:'PAID_MESSAGE_REQUIRED', delivery_stars:200, review_publish_allowed:false},
    {...groupDelivery, action_id:'private', target_url:'https://t.me/+PrivateValue', delivery_status:'MESSAGE_PRICE_UNKNOWN',
      delivery_stars:'<b>unsafe</b>', review_publish_allowed:false},
  ];
  const ui = await reviewFixture(() => actions); t.after(ui.close);
  const {w,d} = ui;
  const row = id => d.querySelector('#workspace-review-queue [data-review-community-action="'+id+'"]').closest('article');
  assert.match(row('recent').textContent, /@studio_one.*Last published.*28 Dec.*23:22 MSK.*31 Dec.*23:22:13 MSK/s);
  assert.match(row('paid').textContent, /@studio_two.*200 Stars/s);
  assert.doesNotMatch(row('paid').textContent,/23:22/);
  assert.doesNotMatch(row('private').textContent,/PrivateValue|unsafe/);
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  row('recent').querySelector('button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent,/31 Dec.*23:22:13 MSK/);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  assert.equal(d.getElementById('community-action-skip').hidden,false);
  d.getElementById('community-action-close').click();
  const picker = d.getElementById('partizan-ui-language');
  picker.value='ru'; picker.dispatchEvent(new w.Event('change',{bubbles:true})); await flush();
  assert.match(row('paid').textContent,/200 звёзд/);
  assert.match(row('recent').textContent,/31 дек.*23:22:13 МСК/);
  assert.match(d.querySelector('[data-action-id="paid"]').textContent,/200 звёзд/);
  actions = [{...groupDelivery, action_id:'recent'}];
  newReviewCheck(w,'2027-01-01T10:00:00Z'); await flush(); await flush();
  assert.equal(row('recent').dataset.draftState,'ready');
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery protects unknown outcomes even after a plan change and invalidates earlier consent', async t => {
  let actions = [groupDelivery];
  const ui = await reviewFixture(() => actions); t.after(ui.close);
  const {w,d} = ui, queue=d.getElementById('workspace-review-queue');
  queue.querySelector('button').click();
  d.getElementById('community-action-confirm').click();
  actions = [{...groupDelivery,action_status:'APPROVED',execution_outcome:'IN_PROGRESS',review_close_allowed:true}];
  newReviewCheck(w,'2026-12-28T21:00:00Z'); await flush(); await flush();
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  assert.equal(d.getElementById('community-action-confirm').checked,false);
  assert.equal(d.getElementById('task-review-badge').hidden,true);
  d.getElementById('community-action-close').click();
  queue.querySelector('button').click();
  for (const id of ['publish','skip','save','confirm-label']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  d.getElementById('community-action-close').click();
  actions=[{...actions[0], saved_from_previous_plan:true, review_queue_eligible:false, delivery_status:'DELIVERY_UNKNOWN'}];
  newReviewCheck(w,'2026-12-29T08:00:00Z'); await flush(); await flush();
  const previous = d.getElementById('review-previous-drafts');
  assert.match(previous.textContent,/@studio_one.*Delivery unconfirmed/s);
  assert.match(d.querySelector('[data-action-id="sample-comment"]').textContent,/Delivery unconfirmed/);
  assert.doesNotMatch(d.querySelector('[data-action-id="sample-comment"]').textContent,/has not been sent/);
  previous.querySelector('button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent,/Do not send again/);
  for (const id of ['publish','skip','save','confirm-label']) assert.equal(d.getElementById('community-action-'+id).hidden,true);
  assert.deepEqual(mutations(ui),[]); assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery lets an owner close only an eligible old approval without sending', async t => {
  const action={...groupDelivery, action_status:'APPROVED', saved_from_previous_plan:true, review_queue_eligible:false,
    review_publish_allowed:false, review_edit_allowed:false, review_close_allowed:true, delivery_status:'NOT_SENT'};
  const ui=await open('/workspace',{query:'?project=project-1',respond:manageRespond(manageChannels(),call=>{
    if(call.url.endsWith('/community-actions'))return [action];
    if(call.method==='PATCH'&&call.url.endsWith('/draft')){Object.assign(action,{review_close_allowed:false,action_status:'SKIPPED'});return {};}
  })}); t.after(ui.close);
  const {d}=ui, previous=d.getElementById('review-previous-drafts');
  assert.match(previous.textContent,/No publication confirmed/);
  previous.querySelector('button').click();
  assert.equal(d.getElementById('community-action-edit'),null);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  const close=d.getElementById('community-action-skip');
  assert.equal(close.hidden,false);
  assert.equal(close.textContent,'Close without sending');
  assert.match(d.getElementById('community-action-policy-note').textContent,/history/);
  close.click();close.click();await flush();await flush();
  assert.deepEqual(mutations(ui).map(c=>[c.method,c.url,c.body]),[
    ['PATCH','/customer/workspace/project-1/telegram/actions/sample-comment/draft',{
      expected_target_url:action.target_url,expected_content_text:action.content_text,edited_text:null,close_without_sending:true}],
  ]);
  assert.equal(previous.hidden,true);
  assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery refreshes a rejected approval and never retries the send',async t=>{
  const action={...groupDelivery, action_id:'paused'};
  const ui=await open('/workspace',{query:'?project=project-1',
    fail:{'/customer/workspace/project-1/telegram/actions/paused/publish':409},
    respond:manageRespond(manageChannels(),call=>{
      if(call.url.endsWith('/telegram/connection'))return {status:'ACTIVE',telegram_user_id:27};
      if(call.url.endsWith('/community-actions'))return [action];
      if(call.url.endsWith('/publish'))Object.assign(action,{action_status:'APPROVED',review_publish_allowed:false,
        delivery_status:'COOLDOWN',delivery_retry_at:'2026-12-28T21:52:13Z'});
    })}); t.after(ui.close);
  const {d}=ui;
  d.querySelector('#workspace-review-queue button').click();
  d.getElementById('community-action-confirm').click();d.getElementById('community-action-publish').click();
  await flush();await flush();
  assert.match(d.getElementById('community-action-result').textContent,/00:52:13 MSK/);
  assert.match(d.getElementById('workspace-review-queue').textContent,/00:52:13 MSK/);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  assert.deepEqual(mutations(ui).map(c=>c.method),['POST']);assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery in registry and search separates paid chat from access checks', async t=>{
  const activity=activityExample();
  const targets=['PAID_MESSAGE_REQUIRED','MESSAGE_PRICE_UNKNOWN'].map((code,i)=>({
    handle:'studio_'+i, mode:'STANDALONE_POST', access:'PRECHECK_FAILED', reason:'PRECHECK_FAILED',
    access_failure:code, required_stars:i?'<script>unsafe</script>':200}));
  const ui=await open('/workspace',{query:'?project=project-1',fixture:acquisitionFixture(),respond:call=>{
    if(call.url.endsWith('/telegram-communities')) return targets.map(row=>({
      community_id:row.handle, title:row.handle, audience_decision:'CONFIRMED', group_suitability:'ELIGIBLE',
      write_access_state:'RECHECK_REQUIRED',write_access_failure:row.access_failure, required_stars:row.required_stars}));
    if(call.url.endsWith('/telegram-discovery')) return {activity,stages:[],latest_search:{
      completed_at:activity.last_success_at,draftable_targets:0,
      access:{checked:2,ready:0,excluded:2,join_required:0,blocked:1,check_failed:1,other:0},
      target_selection:{total:2,partial:false,targets}}};
  }});t.after(ui.close);
  const note=()=>ui.d.querySelector('[data-latest-search-access-note]').textContent;
  assert.match(note(),/Free posting unavailable \(1\).*1 access check could not finish/);
  for(const node of ui.d.querySelectorAll('#tg-saved-list,[data-target-selection]')){
    assert.match(node.textContent,/200 Stars/);assert.match(node.textContent,/verify the message price/);
    assert.doesNotMatch(node.textContent,/unsafe|PAID_MESSAGE_REQUIRED|MESSAGE_PRICE_UNKNOWN/);
  }
  const picker=ui.d.getElementById('partizan-ui-language');
  picker.value='ru';picker.dispatchEvent(new ui.w.Event('change',{bubbles:true}));await flush();
  assert.match(note(),/Бесплатная отправка недоступна \(1\).*Незавершённые проверки \(1\)/);
  assert.match(ui.d.querySelector('[data-target-selection]').textContent,/200 звёзд/);
  assert.deepEqual(mutations(ui),[]);assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery never repeats a refused closure or offers another send',async t=>{
  const action={...groupDelivery,action_status:'APPROVED',review_publish_allowed:false,
    review_edit_allowed:false,review_close_allowed:true,delivery_status:'PAID_MESSAGE_REQUIRED',delivery_stars:200};
  const ui=await open('/workspace',{query:'?project=project-1',
    fail:{'/customer/workspace/project-1/telegram/actions/sample-comment/draft':409},
    respond:manageRespond(manageChannels(),call=>{
      if(call.url.endsWith('/telegram/connection'))return {status:'ACTIVE',telegram_user_id:27};
      if(call.url.endsWith('/community-actions'))return [action];
      if(call.method==='PATCH')Object.assign(action,{review_close_allowed:false,delivery_status:'DELIVERY_UNKNOWN'});
    })}); t.after(ui.close);
  const {d}=ui,close=()=>d.getElementById('community-action-skip');
  d.querySelector('#workspace-review-queue button').click();
  assert.match(d.getElementById('community-action-policy-note').textContent,/200 Stars/);
  close().click();await flush();await flush();close().click();await flush();
  assert.match(d.getElementById('community-action-result').textContent,/Closure unconfirmed/);
  assert.match(d.getElementById('workspace-review-queue').textContent,/Do not send again/);
  assert.equal(close().hidden,true);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  assert.deepEqual(mutations(ui).map(c=>c.method),['PATCH']);assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery reads only the known price fields from a failed receipt', async t=>{
  const action={...groupDelivery};
  const ui=await open('/workspace',{query:'?project=project-1',respond:manageRespond(manageChannels(),call=>{
    if(call.url.endsWith('/telegram/connection'))return {status:'ACTIVE',telegram_user_id:27};
    if(call.url.endsWith('/community-actions'))return [action];
    if(call.url.endsWith('/publish')){
      Object.assign(action,{action_status:'APPROVED',review_publish_allowed:false,delivery_status:'PAID_MESSAGE_REQUIRED',
        delivery_stars:200,review_close_allowed:true,execution_outcome:'FAILED',execution_message:'sensitive detail'});
      return {outcome:'FAILED',metadata:{error_code:'PAID_MESSAGE_REQUIRED',required_stars:200,raw:'sensitive detail'}};
    }
  })}); t.after(ui.close);
  const {d}=ui;
  d.querySelector('#workspace-review-queue button').click();
  d.getElementById('community-action-confirm').click();d.getElementById('community-action-publish').click();
  await flush();await flush();
  assert.match(d.getElementById('community-action-result').textContent,/200 Stars/);
  assert.match(d.getElementById('workspace-review-queue').textContent,/200 Stars/);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  assert.doesNotMatch(d.body.textContent,/sensitive detail/);
  assert.deepEqual(mutations(ui).map(c=>c.method),['POST']);assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery drops a late receipt after switching projects', async t=>{
  let finish;
  const receipt=new Promise(resolve=>{finish=resolve;});
  const ui=await open('/workspace',{query:'?project=project-1',respond:manageRespond(manageChannels(),call=>{
    if(call.url.endsWith('/telegram/connection'))return {status:'ACTIVE',telegram_user_id:27};
    if(call.url.endsWith('/community-actions'))return [groupDelivery];
    if(call.url.endsWith('/publish'))return receipt;
  })}); t.after(ui.close);
  const {w,d}=ui;
  d.querySelector('#workspace-review-queue button').click();
  d.getElementById('community-action-confirm').click();d.getElementById('community-action-publish').click();
  await flush();
  w.history.replaceState({},'', '/workspace?project=other');
  w.dispatchEvent(new w.CustomEvent('partizan:workspace-loading',{detail:{projectId:'other'}}));
  finish({outcome:'EXECUTED',executed_url:'https://t.me/studio_one/75'});
  await flush();await flush();
  assert.equal(d.getElementById('community-action-modal'),null);
  assert.doesNotMatch(d.body.textContent,/studio_one\/75/);
  assert.deepEqual(mutations(ui).map(c=>c.method),['POST']);assert.deepEqual(ui.errors,[]);
});

test('Telegram group delivery applies an unresolved server check after an ambiguous failure', async t=>{
  const action={...groupDelivery};
  const ui=await open('/workspace',{query:'?project=project-1',respond:manageRespond(manageChannels(),call=>{
    if(call.url.endsWith('/telegram/connection'))return {status:'ACTIVE',telegram_user_id:27};
    if(call.url.endsWith('/community-actions'))return [action];
    if(call.url.endsWith('/publish')){
      Object.assign(action,{action_status:'APPROVED',review_publish_allowed:false,
        delivery_status:'DELIVERY_UNKNOWN',execution_outcome:'FAILED'});
      return {outcome:'FAILED',metadata:{provider_error_type:'sensitive detail'}};
    }
  })}); t.after(ui.close);
  const {d}=ui;
  d.querySelector('#workspace-review-queue button').click();
  d.getElementById('community-action-confirm').click();d.getElementById('community-action-publish').click();
  await flush();await flush();
  assert.match(d.getElementById('community-action-result').textContent,/Do not send again/);
  assert.equal(d.getElementById('community-action-publish').hidden,true);
  assert.doesNotMatch(d.body.textContent,/sensitive detail/);
  assert.deepEqual(mutations(ui).map(c=>c.method),['POST']);assert.deepEqual(ui.errors,[]);
});
