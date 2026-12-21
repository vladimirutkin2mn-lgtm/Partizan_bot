const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const read = file => fs.readFileSync(path.join(__dirname, '../../app/web', file), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

async function showSearch(t, targets) {
  const {window: w} = new JSDOM(read('workspace.v1.html'), {
    url: 'https://partizan.test/workspace?project=sample', runScripts: 'outside-only',
  });
  t.after(() => w.close());
  const d = w.document;
  d.getElementById('workspace').classList.remove('hidden');
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  const selection = {total:targets.length, partial:false, targets};
  const latest = {
    completed_at:'2026-12-19T16:45:00Z', draftable_targets:0, drafts_prepared:0, target_selection:selection,
    access:{checked:targets.length, ready:targets.length, join_required:0, excluded:0},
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
  t.after(() => assert.ok(methods.every(method => method === 'GET')));
  return {w, d, details, summary};
}

test('group previews and reserved drafts stay separate from eligible senders in search and pool', async t => {
  const {w, d, details, summary} = await showSearch(t, [
    {handle:'first_group', mode:'GROUP_REPLY', access:'READY', reason:'GROUP_DRAFT_AVAILABLE'},
    {handle:'second_group', mode:'STANDALONE_POST', access:'READY', reason:'GROUP_DRAFT_PENDING'},
  ]);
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
});

test('group search explains format and draft changes separately and links to the observed message', async t => {
  const {w, d, details} = await showSearch(t, [
    {handle:'first_group', mode:'GROUP_REPLY', access:'READY', reason:'GROUP_DRAFT_AVAILABLE',
      format_reason:'REPLY_QUESTION', draft_reason:'REPLACE', latest_message_id:842, text:'PRIVATE'},
    {handle:'second_group', mode:'STANDALONE_POST', access:'READY', reason:'GROUP_DRAFT_PENDING',
      format_reason:'NO_CUE', draft_reason:'RECENT', latest_message_id:42},
    {handle:'third_group', mode:'STANDALONE_POST', access:'READY', reason:'GROUP_DRAFT_PENDING',
      format_reason:'NO_CONTEXT', draft_reason:'NO_FRESH_CONTEXT'},
    {handle:'fourth_group', mode:'STANDALONE_POST', access:'READY', reason:'GROUP_DRAFT_PENDING',
      format_reason:'UNSUITABLE', draft_reason:'UNSUITABLE_CONTEXT', latest_message_id:43},
  ]);
  const rows = () => [...details.querySelectorAll('li')].map(row => row.textContent);
  assert.match(rows()[0], /Group reply.*asked a question.*preview draft only.*can be updated/s);
  assert.match(rows()[1], /Group message.*No question or request.*draft awaiting review.*less than 24 hours/s);
  assert.match(rows()[2], /could not be verified.*No fresh message/s);
  assert.match(rows()[3], /new message was unsuitable for updating the draft.*current draft was kept/s);
  assert.doesNotMatch(rows()[3], /No fresh message|UNSUITABLE_CONTEXT/);
  const links = [...details.querySelectorAll('a')];
  assert.deepEqual(links.map(a => a.href), [
    'https://t.me/first_group/842', 'https://t.me/second_group/42', 'https://t.me/fourth_group/43',
  ]);
  assert.ok(links.every(a => a.target === '_blank' && a.rel === 'noopener noreferrer'));
  assert.doesNotMatch(details.textContent, /PRIVATE|REPLACE|was replaced|was updated/);
  d.documentElement.lang = 'ru';
  w.dispatchEvent(new w.Event('partizan:languagechange'));
  assert.match(rows()[0], /Ответ в группе.*был вопрос.*Открыть сообщение.*Черновик можно обновить/s);
  assert.match(rows()[1], /Сообщение в группу.*просьбы не обнаружено.*меньше суток назад/s);
  assert.match(rows()[2], /сообщение не удалось проверить.*Новой реплики/s);
  assert.match(rows()[3], /Новая реплика не подошла для обновления черновика.*Прежний текст сохранён/s);
  assert.doesNotMatch(rows()[3], /Новой реплики для обновления черновика не нашли|UNSUITABLE_CONTEXT/);
  assert.doesNotMatch(details.textContent, /PRIVATE|REPLY_QUESTION|Open message|обновили|заменили/);
});

test('group evidence rejects invalid message destinations, foreign fields and non-group rows', async t => {
  const group = {handle:'valid_group', mode:'STANDALONE_POST', access:'READY', reason:'GROUP_DRAFT_PENDING',
    latest_message_id:23, format_reason:'<img src=PRIVATE>', draft_reason:'__proto__', url:'https://private.test'};
  const {details} = await showSearch(t, [
    ...[null, '23', -1, 0, 3.5, 1e15, Number.MAX_SAFE_INTEGER + 1].map(id => ({...group, latest_message_id:id})),
    ...['joinchat', 'invoice', 'proxy', 'valid_group/3', 'valid_group?text=PRIVATE',
      'https://t.me/+PRIVATE', 'group_name" onclick="PRIVATE'].map(handle => ({...group, handle})),
    {...group, mode:'CHANNEL_COMMENT', reason:'ELIGIBLE', format_reason:'NO_CUE', draft_reason:'REPLACE'},
  ]);
  assert.equal(details.querySelector('a, button, img, input'), null);
  assert.doesNotMatch(details.innerHTML, /PRIVATE|private.test|invoice|__proto__|No question|can be updated/);
});

test('access failures show a separate reason for each target in both languages', async t => {
  const row = {handle:'public_peer', mode:'CHANNEL_COMMENT', access:'PRECHECK_FAILED', reason:'PRECHECK_FAILED'};
  const {w, d, details} = await showSearch(t, [
    {...row, access_failure:'COMMUNITY_UNAVAILABLE'},
    {...row, access_failure:'DISCUSSION_ACCESS_FLAGS_UNKNOWN'},
    {...row, handle:'public_chat', mode:'GROUP_REPLY', access_failure:'TARGET_NO_LONGER_LATEST',
      format_reason:'REPLY_QUESTION', latest_message_id:42},
    {...row, access_failure:'<img src=private>'},
    {...row, access_failure:'__proto__'},
    {...row, access:'READY', reason:'PENDING', access_failure:'TELEGRAM_WAIT'},
  ]);
  const rows = () => [...details.querySelectorAll('li')].map(node => node.textContent);
  assert.match(rows()[0], /Access check incomplete.*could not open the community/s);
  assert.match(rows()[1], /whether guests can comment/);
  assert.match(rows()[2], /asked a question.*Access check incomplete.*different message was latest/s);
  assert.equal(details.querySelector('a').href, 'https://t.me/public_chat/42');
  assert.doesNotMatch(details.innerHTML, /private|__proto__|requested a pause|TARGET_NO_LONGER_LATEST/);
  assert.equal(details.querySelector('button, img'), null);
  d.documentElement.lang = 'ru';
  w.dispatchEvent(new w.Event('partizan:languagechange'));
  assert.match(rows()[0], /не смог открыть сообщество/);
  assert.match(rows()[1], /могут ли гости комментировать/);
  assert.match(rows()[2], /был вопрос.*Проверка доступа не завершена.*последним было другое сообщение/s);
  assert.doesNotMatch(details.innerHTML, /private|__proto__|запросил паузу|Access check incomplete/);
});
