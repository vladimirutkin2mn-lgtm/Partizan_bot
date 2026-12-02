const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const script = fs.readFileSync(path.resolve(__dirname, '../../app/web/workspace.results-connectors.v1.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
function setup(t, respond) {
  const dom = new JSDOM('<main></main>', {url: 'https://partizan.example/workspace', runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  const win = dom.window, root = win.document.querySelector('main');
  const calls = [], statuses = [];
  win.eval(script);
  const options = {
    request(path, method = 'GET', body) {
      calls.push({path, method, body: body && JSON.parse(JSON.stringify(body))});
      return respond(path, method, body);
    },
    isCurrent: () => true,
    updateStatus: text => statuses.push(text),
    productId: 'product-1',
    productUrl: 'https://site.test/start?coupon=p',
  };
  return {
    win, root, calls, statuses, options,
    mount: asset => win.PartizanResultConnectors.mount(root, {...options, asset}),
    act: name => root.querySelector('[data-rc-action="' + name + '"]').click(),
  };
}

test('Website connectors expose only enabled providers and wait for a verified report before displaying a zero', async t => {
  let data = {available_providers: ['ga4'], authorized: false};
  const ui = setup(t, async (_, method) => {
    if (method === 'PUT') data = {...data, report: {
      start_date: '2026-10-30', end_date: '2026-11-28', total: 0,
      received_at: '2026-11-29T11:10:00Z', by_source: [],
    }};
    return data;
  });
  await ui.mount('website');
  assert.match(ui.root.textContent, /Connect Google Analytics 4/);
  assert.doesNotMatch(ui.root.textContent, /Metrica|0 total/);
  data = {...data, provider: 'ga4', authorized: true, property_id: '123', goal: 'sign_up'};
  await ui.mount('website');
  assert.equal(ui.statuses.length, 0);
  ui.root.querySelector('form').requestSubmit();
  await tick();
  assert.equal(ui.calls.at(-1).method, 'PUT');
  assert.deepEqual(ui.calls.at(-1).body, {property_id: '123', goal: 'sign_up'});
  assert.match(ui.root.textContent, /0 total/);
  assert.match(ui.statuses.at(-1), /report received.*UTC/);
  const source = ui.root.querySelector('select');
  source.value = 'meta';
  source.dispatchEvent(new ui.win.Event('change'));
  const link = new URL(ui.root.querySelector('[name="rc-link"]').value);
  assert.equal(link.searchParams.get('utm_medium'), 'meta');
  assert.equal(link.searchParams.get('utm_source'), 'partizan');
  assert.equal(link.searchParams.get('utm_campaign'), 'product-1');
  assert.equal(link.searchParams.get('coupon'), 'p');
  ui.act('disconnect');
  assert.equal(ui.calls.filter(call => call.method === 'DELETE').length, 0);
});

test('Pending website authorization cannot navigate to an unexpected domain or update a different asset', async t => {
  let finish;
  const ui = setup(t, async (path, method) => {
    if (path === '/analytics/authorize') return {authorization_url: 'https://example.test/authorize'};
    if (path === '/analytics') return {available_providers: ['ga4']};
    if (path === '/telegram-membership' && method === 'GET') return new Promise(resolve => {finish = resolve;});
  });
  await ui.mount('website');
  ui.act('authorize'); await tick();
  assert.match(ui.root.textContent, /could not be verified/);
  const pending = ui.mount('channel');
  await ui.mount('bot');
  finish({available: true, chat_type: 'channel', chat_title: 'Other project'});
  await pending;
  assert.equal(ui.root.textContent, '');
  assert.equal(ui.statuses.length, 0);
});

test('Membership stays unverified until the chat is selected and counts only the invite links reported by Telegram', async t => {
  let data = {available: true, bot_username: 'resultbot', chat_title: null, links: []};
  const ui = setup(t, async (path, method) => {
    if (path.endsWith('/challenge')) return {connect_url: 'https://t.me/resultbot?start=synthetic'};
    if (path.endsWith('/links')) data = {...data, links: [
      {source: 'telegram', invite_url: 'https://t.me/+synthetic', joins: 0},
    ]};
    return data;
  });
  await ui.mount('group');
  assert.match(ui.root.textContent, /@resultbot/);
  assert.equal(ui.root.querySelector('a'), null);
  ui.act('challenge'); await tick();
  assert.deepEqual(ui.calls.at(-1).body, {asset_type: 'group'});
  assert.match(ui.root.querySelector('a').href, /t\.me\/resultbot/);
  assert.equal(ui.statuses.length, 0);
  data = {...data, chat_type: 'supergroup', chat_title: 'Demo <script>1</script>'};
  ui.act('reload'); await tick();
  assert.equal(ui.root.querySelector('script'), null);
  assert.match(ui.root.textContent, /Connected to Demo/);
  assert.doesNotMatch(ui.root.textContent, /0 confirmed joins/);
  ui.act('create-invite'); await tick();
  assert.deepEqual(ui.calls.at(-1), {path: '/telegram-membership/links', method: 'POST', body: {source: 'telegram'}});
  assert.match(ui.root.textContent, /Telegram · 0 confirmed joins/);
  assert.equal(ui.root.querySelector('select option[value="telegram"]'), null);
  await ui.mount('channel');
  assert.doesNotMatch(ui.root.textContent, /Connected to Demo/);
});

test('Unavailable membership shows native instructions and failed reads can be retried', async t => {
  let failed = true;
  const ui = setup(t, async () => {
    if (failed) throw new Error('Connection temporarily unavailable.');
    return {available: false};
  });
  await ui.mount('channel');
  assert.match(ui.root.textContent, /Connection temporarily unavailable/);
  failed = false;
  ui.act('reload'); await tick();
  assert.match(ui.root.textContent, /Those counts stay in Telegram/);
  assert.equal(ui.calls.every(call => call.method === 'GET'), true);
});

test('Analytics cancellation returns to the selected workspace with a readable status', async t => {
  const ui = setup(t, () => ({available_providers: ['ga4'], authorized: false}));
  ui.win.history.replaceState({}, '', '/workspace?project=project-1&results_analytics=declined#/results/connect');
  await ui.mount('website');
  assert.match(ui.root.querySelector('[role=status]').textContent, /authorization was cancelled/);
  assert.equal(ui.win.location.search, '?project=project-1');
  assert.equal(ui.win.location.hash, '#/results/connect');
});
