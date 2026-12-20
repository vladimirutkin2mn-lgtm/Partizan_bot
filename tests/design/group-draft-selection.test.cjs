const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const read = file => fs.readFileSync(path.join(__dirname, '../../app/web', file), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

test('group previews and reserved drafts stay separate from eligible senders in search and pool', async t => {
  const {window: w} = new JSDOM(read('workspace.v1.html'), {
    url: 'https://partizan.test/workspace?project=sample', runScripts: 'outside-only',
  });
  t.after(() => w.close());
  const d = w.document;
  d.getElementById('workspace').classList.remove('hidden');
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  const targets = [
    {handle:'first_group', mode:'GROUP_REPLY', access:'READY', reason:'GROUP_DRAFT_AVAILABLE'},
    {handle:'second_group', mode:'STANDALONE_POST', access:'READY', reason:'GROUP_DRAFT_PENDING'},
  ];
  const selection = {total:2, partial:false, targets};
  const latest = {
    completed_at:'2026-12-19T16:45:00Z', draftable_targets:0, drafts_prepared:0, target_selection:selection,
    access:{checked:2, ready:2, join_required:0, excluded:0},
  };
  const allocation = {
    status:'NEED_DATA', enabled:false, draft_only:true,
    last_search:{total:2, eligible:0, reasons:{GROUP_DRAFT_AVAILABLE:1, GROUP_DRAFT_PENDING:1}},
  };
  const methods = [];
  w.fetch = async (url, init) => {
    methods.push(init.method || 'GET');
    const data = url.endsWith('/telegram-discovery') ? {latest_search:latest, stages:[]}
      : url.endsWith('/telegram-pool') ? {accounts:[], allocation} : [];
    return {ok:true, status:200, json:async () => data};
  };
  w.eval(read('workspace.live-opportunities.v1.js'));
  w.eval(read('workspace.telegram-pool.v1.js'));
  await tick();
  const details = d.querySelector('[data-target-selection]');
  const summary = d.querySelector('[data-latest-search-targets]');
  assert.match(summary.textContent, /assigned sender · 0 of 2.*preview only · 1.*open draft · 1/);
  assert.match(details.textContent, /Group reply.*preview draft only.*Sending is unavailable/s);
  assert.match(details.textContent, /Group message.*draft awaiting review/s);
  assert.equal(details.querySelector('a,button'), null);
  d.documentElement.lang = 'ru';
  w.dispatchEvent(new w.Event('partizan:languagechange'));
  assert.match(summary.textContent, /отправителем · 0 из 2.*просмотра · 1.*черновиком · 1/);
  assert.match(details.textContent, /Ответ в группе.*Отправка недоступна.*Сообщение в группу.*на рассмотрении/s);
  w.dispatchEvent(new w.CustomEvent('partizan:workspace-snapshot', {detail:{
    projectId:'sample', data:{project:{project_id:'sample'}, telegram_pool_available:true, account:{account_id:'owner'}},
  }}));
  d.getElementById('settings-telegram-pool').click();
  await tick();
  const previous = d.querySelector('.pool-search');
  assert.match(previous.textContent, /отправителем · 0 из 2.*групповой черновик для просмотра.*на рассмотрении/s);
  assert.deepEqual([...previous.querySelectorAll('dd')].map(el => el.textContent), ['1','1']);
  assert.ok(methods.every(method => method === 'GET'));
});
