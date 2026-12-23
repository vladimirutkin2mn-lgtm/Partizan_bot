const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const web = path.resolve(__dirname, '../../app/web');
const script = fs.readFileSync(path.join(web,'workspace.audience-audit.v1.js'), 'utf8');
const tick = () => new Promise(resolve => setTimeout(resolve, 6));
const response = value => ({ok:true, status:200, json:async () => value});
const saved = {
  status:'READY', project_id:'one', revision:'abc123def456789', created_at:'2026-12-23T08:00:00Z',
  source:'MODEL', generated_count:3, ranked_count:2, duration_ms:12345,
  calls:[{model:'example-model', estimated_cost_usd:'0.0123', pricing_version:'v-test', input_tokens:4242}],
  prompt_kind:'RECORDED', messages:[{role:'user', content:'<script>malicious()</script>'}],
  candidates:[{title:'one'}, {title:'two'}, {title:'more'}],
  duplicate_clusters:[{canonical:'one',duplicates:['more']}],
  icps:[
    {rank:1,score:88.5,title:'<img src=x>', score_breakdown:{pain_intensity:7}, rationale:['Hypothesis']},
    {rank:2,score:70,title:'second',alternatives:['a','b'],trigger:'Some trigger', duplicate_of:'original'},
  ],
  preview:{status:'FOUND',telegram_invite:true,query:'<a href="https://example.test">link</a>',title:'Example',duration_ms:54000,
    rationale:'Target segment',calls:[]},
};
function setup(t, fetch = () => response(saved)) {
  const dom = new JSDOM(`<main id="workspace"><select id="project-switcher">
    <option value="one">One</option><option value="two">Two</option></select>
    <section data-tab-panel="activity"><section id="workspace-strategy-summary"></section></section></main>`,
    {url:'https://example.test/workspace?project=one#/strategy', runScripts:'outside-only'});
  const w = dom.window, d = w.document, calls = [];
  t.after(() => w.close());
  const emit = (type,detail) => w.dispatchEvent(new w.CustomEvent('partizan:'+type,{detail}));
  const receive = (id, available = true) => emit('workspace-snapshot', {
    projectId:id, data:{project:{project_id:id},audience_audit_available:available},
  });
  w.fetch = async (url,options) => { calls.push({url,options}); return fetch(); };
  w.eval(script);
  const panel = () => d.getElementById('workspace-audience-audit');
  const open = async () => { panel().querySelector('summary').click(); await tick(); };
  return {w,d,emit,receive,calls,panel,open};
}

test('only the selected operator project can request results, once on expansion, via GET', async t => {
  const ui = setup(t);
  ui.receive('one', 'true'); ui.receive('two');
  assert.equal(ui.panel(),null);
  ui.receive('one'); ui.receive('one');
  const p = ui.panel();
  assert.equal(p.dataset.designGroup,'research');
  assert.equal(p.previousElementSibling.id,'workspace-strategy-summary');
  assert.equal(ui.calls.length,0);
  await ui.open();
  assert.equal(ui.calls.length,1);
  const [{url,options}] = ui.calls;
  assert.equal(url,'/customer/workspace/one/audience-audit');
  assert.equal(options.method,'GET'); assert.equal(options.cache,'no-store'); assert.equal(options.credentials,'same-origin');
  assert.equal(p.querySelectorAll('script,img,a').length,0);
  assert.equal(p.querySelectorAll('pre')[0].textContent,saved.messages[0].content);
  assert.deepEqual(JSON.parse(p.querySelectorAll('pre')[1].textContent),saved.candidates);
  for (const value of ['second','Some trigger','a · b','original','88.5 / 100','12.345 s','54 s','Recorded prompt',
    'v-test','4242','0.0123','example-model','Target segment','Grouped duplicates','abc123def456']) assert.ok(p.textContent.includes(value), value);
  const first = p.querySelector('details');
  first.open = true;
  ui.d.documentElement.lang = 'ru'; ui.emit('languagechange');
  assert.equal(p.querySelector('details').open,true);
  assert.match(p.textContent,/Как сформированы сегменты аудитории/);
  assert.match(p.textContent,/Сохранённый промпт/);
  assert.match(p.textContent,/ссылка-приглашение в Telegram/);
  assert.match(p.textContent,/12,345 с/);
  assert.equal(ui.calls.length,1);
  ui.receive('one',false); assert.equal(ui.panel(),null);
});

test('historical rows label reconstructed prompts and unknown timings, costs and original candidates', async t => {
  const ui = setup(t, () => response({...saved, source:'LEGACY_TEMPLATE', prompt_kind:'RECONSTRUCTED',
    candidates:[], calls:[], duration_ms:null, created_at:null, preview:null}));
  ui.receive('one'); await ui.open();
  const content = ui.panel().textContent;
  assert.match(content,/Template marker/); assert.match(content,/Reconstructed prompt/);
  assert.match(content,/original request may have differed/); assert.match(content,/No model, token or cost records/);
  assert.match(content,/original candidates were not saved/); assert.match(content,/Not recorded/);
  assert.doesNotMatch(content,/Recorded prompt|\$0\.00|1970/);
  ui.emit('product-evidence-ready',{projectId:'one',data:{product_revision_id:'new'}});
  assert.equal(ui.panel().open,false); assert.doesNotMatch(ui.panel().textContent,/Some trigger/);
});

test('pending reads and visible rows are cleared on switching project or losing access', async t => {
  let resolve;
  const ui = setup(t, () => new Promise(done => { resolve = done; }));
  ui.receive('one'); await ui.open();
  const switcher = ui.d.getElementById('project-switcher');
  switcher.value = 'two'; switcher.dispatchEvent(new ui.w.Event('change'));
  assert.equal(ui.calls[0].options.signal.aborted,true);
  ui.receive('two'); ui.receive('one'); resolve(response(saved)); await tick();
  assert.doesNotMatch(ui.panel().textContent,/Some trigger/);
  await ui.open(); resolve(response({...saved,project_id:'two'})); await tick();
  assert.match(ui.panel().textContent,/Some trigger/);
  ui.emit('workspace-refresh-failed',{projectId:'two',accessLost:true});
  assert.equal(ui.panel(),null);
});

test('parallel product reads keep the matching audit open but hide superseded results', async t => {
  let resolve;
  const ui = setup(t, () => new Promise(done => { resolve = done; }));
  ui.receive('one'); await ui.open();
  const revision = id => ui.emit('product-evidence-ready', {projectId:'one',data:{product_revision_id:id}});
  revision(saved.revision); resolve(response(saved)); await tick();
  assert.equal(ui.panel().open,true); assert.match(ui.panel().textContent,/Some trigger/);
  ui.panel().open = false; await tick(); await ui.open();
  revision('updated'); resolve(response(saved)); await tick();
  assert.match(ui.panel().textContent,/earlier product version/);
  assert.doesNotMatch(ui.panel().textContent,/Some trigger/);
});

test('wrong project, failures, ungenerated and stale results never display private rows', async t => {
  const responses = [response({...saved,project_id:'two'}), {ok:false,status:500},
    response({...saved,status:'STALE'}), response({...saved,status:'NOT_GENERATED'}), {ok:false,status:403}];
  const ui = setup(t, () => responses.shift());
  ui.receive('one'); await ui.open();
  const p = ui.panel();
  assert.match(p.textContent,/Could not read/); assert.doesNotMatch(p.textContent,/Some trigger/);
  p.querySelector('button').click(); await tick(); assert.match(p.textContent,/Could not read/);
  p.querySelector('button').click(); await tick(); assert.match(p.textContent,/earlier product version/);
  assert.doesNotMatch(p.textContent,/Some trigger/);
  p.open = false; await tick(); await ui.open();
  assert.match(p.textContent,/No saved audience/); assert.doesNotMatch(p.textContent,/Some trigger/);
  p.open = false; await tick(); await ui.open(); assert.equal(ui.panel(),null);
});

test('empty Telegram run still exposes its real queries, failures and separate cache reads in both languages', async t => {
  const attempts = [
    {rank:1,language:'ru',query:'site:t.me "Orchard" сад <img src=x>',surface:'chat',cached:false,
      outcome:'results',duration_ms:1120,results:[{reason:'invite'},{reason:'language_mismatch',target:'@orchard/17',language:'en',tracking_removed:true}]},
    {rank:2,language:'en',query:'orchard chat',surface:'chat',cached:false,outcome:'empty',results:[]},
    {rank:3,language:'ru',query:'сад',surface:'channel',cached:false,outcome:'error',results:[]},
    {rank:4,language:'en',query:'orchard channel',surface:'channel',cached:true,outcome:'no_cached_hits',results:[]},
  ];
  const ui = setup(t, () => response({...saved,preview:{status:'NEEDS_MORE_RESEARCH',attempts}}));
  ui.receive('one'); await ui.open();
  const panel = ui.panel();
  assert.equal(panel.querySelectorAll('.audit-query').length,4);
  assert.equal(panel.querySelector('img'),null);
  assert.match(panel.textContent,/New queries3Cache reads1Links returned by new queries2/);
  assert.match(panel.textContent,/No sources returned/); assert.match(panel.textContent,/Request failed/);
  assert.match(panel.textContent,/No saved matches/); assert.match(panel.textContent,/1.12 s/);
  assert.match(panel.textContent,/@orchard\/17Language outside selection · EN · UTM tags removed/);
  assert.equal(panel.querySelector('.audit-phrase').textContent,attempts[0].query);
  panel.querySelector('.audit-query').open = true;
  ui.d.documentElement.lang = 'ru'; ui.emit('languagechange');
  assert.equal(panel.querySelector('.audit-query').open,true);
  assert.match(panel.textContent,/Закрытая ссылка или приглашение/);
  assert.match(panel.textContent,/Ошибка запроса/);
  assert.match(panel.textContent,/Проверки кеша1/);
  assert.equal(ui.calls.length,1);
});
