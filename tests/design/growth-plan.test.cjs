const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const web = path.resolve(__dirname, '../../app/web');
const markup = fs.readFileSync(path.join(web,'workspace.v1.html'),'utf8');
const script = fs.readFileSync(path.join(web,'workspace.growth-plan.v1.js'),'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
function response({project = 'one', revision = 0, request, stale = false} = {}) {
  const params = request || {days:30,budget_usd:'120',target_customers:12,max_cac_usd:null};
  const opt = {profiles:2,actions:40,spend_usd:'80',expected_customers:'8',goal_gap:'4',unspent_usd:'40',cac_usd:'10'};
  return {
    project_id:project,product_id:'product-' + project,goal_event:'BOT_START',goal_revision:'g1',
    mechanism_supported:true,execution_authorized:false,can_save:true,allowed_channels:['TELEGRAM'],
    as_of:new Date().toISOString(),expires_at:new Date(Date.now()+60000).toISOString(),snapshot_hash:'snap-'+project,
    request:params,
    quote:{status:'ready',selected:opt,reasons:['supply_limited'],required_actions:60,required_budget_usd:'120',
      options:[{profiles:0,actions:0,spend_usd:'0',expected_customers:'0'},
        {profiles:1,actions:30,spend_usd:'60',expected_customers:'6'},opt,
        {profiles:3,actions:40,spend_usd:'80',expected_customers:'8'}]},
    wallet:{spendable_usd:'3.25',launch_limit_remaining_usd:'5',reconciliation_required:false},
    facts:{period_days:30,goal_count:null,confirmed_telegram_publications:12,known_communities:40},
    diagnostics:['wallet_spendable_shortfall','wallet_launch_limit_shortfall'],
    current_version:revision ? {revision,stale,saved_at:new Date().toISOString(),request:params} : null,
  };
}

function setup(t, respond = () => response()) {
  const dom = new JSDOM(markup, {url:'https://partizan.example/workspace?project=one',runScripts:'outside-only'});
  t.after(() => dom.window.close());
  const w = dom.window, d = w.document, $ = id => d.getElementById(id);
  $('workspace').classList.remove('hidden');
  const panel = $('workspace-growth-plan'), switcher = $('project-switcher');
  switcher.replaceChildren(new w.Option('One','one'),new w.Option('Two','two'));
  switcher.value = 'one';
  const emit = (name,detail) => w.dispatchEvent(new w.CustomEvent('partizan:'+name,{detail}));
  const calls = [];
  w.fetch = async (url, options) => {
    const call = {url,method:options.method,body:options.body == null ? null : JSON.parse(options.body)};
    calls.push(call);
    const result = await respond(call);
    return result?.status ? {ok:result.status < 400,status:result.status,json:async () => result.payload}
      : {ok:true,status:200,json:async () => result};
  };
  w.eval(script);
  const receive = id => emit('workspace-ready',{projectId:id,data:{project:{project_id:id}}});
  const openStrategy = () => {
    panel.removeAttribute('data-design-hidden'); emit('workspace-navigate',{section:'strategy'});
  };
  const value = (id,v) => { const input=$('growth-plan-'+id);input.value=v;input.dispatchEvent(new w.Event('input',{bubbles:true})); };
  return {w,d,$,panel,calls,receive,emit,openStrategy,value,
    calculate:()=>$('growth-plan-form').requestSubmit(),save:()=>$('growth-plan-save').click()};
}

test('lazy read, preview and explicit save preserve budget/goal meanings without spending or refreshing the workspace', async t => {
  const ui = setup(t,call => response({revision:call.url.endsWith('/growth-plans') ? 1 : 0,request:call.body ? {
    days:call.body.days,budget_usd:call.body.budget_usd,target_customers:call.body.target_customers,max_cac_usd:call.body.max_cac_usd
  } : undefined}));
  ui.receive('one'); await tick();
  assert.equal(ui.calls.length,0);
  ui.openStrategy(); await tick();
  assert.deepEqual(ui.calls.map(c => [c.method,c.url]),[['GET','/customer/workspace/one/growth-plan']]);
  assert.match(ui.panel.textContent,/Expected results/);
  const metrics = ui.panel.querySelectorAll('.growth-plan-metrics strong');
  assert.deepEqual([...metrics].map(node=>node.textContent),['8','$80.00','2']);
  assert.match(ui.panel.textContent,/remaining gap: 4/);
  assert.match(ui.panel.textContent,/Estimated cost per result: \$10\.00/);
  assert.match(ui.panel.textContent,/currently available balance is below the proposed spend/);
  assert.match(ui.panel.textContent,/remaining launch limit is below the proposed spend/);
  assert.match(ui.panel.textContent,/Available for new spend now/);
  assert.match(ui.panel.textContent,/\$3\.25/);
  assert.match(ui.panel.textContent,/Missing measurement data is unavailable/);

  ui.value('budget','0');
  assert.equal(ui.$('growth-plan-save').disabled,true);
  ui.calculate(); await tick();
  assert.equal(ui.calls.at(-1).url,'/customer/workspace/one/growth-plan/preview');
  assert.deepEqual(ui.calls.at(-1).body,{days:30,budget_usd:'0',target_customers:12,max_cac_usd:null});
  assert.equal(ui.$('growth-plan-save').disabled,false);
  ui.save(); await tick();
  assert.equal(ui.calls.at(-1).url,'/customer/workspace/one/growth-plans');
  assert.equal(ui.calls.at(-1).body.snapshot_hash,'snap-one');
  assert.equal(ui.calls.at(-1).body.expected_revision,0);
  assert.ok(ui.calls.at(-1).body.idempotency_key);
  assert.match(ui.panel.textContent,/Saved version 1/);
  assert.match(ui.panel.textContent,/Promotion settings and spending permissions are unchanged/);
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.equal(ui.calls.length,3);
});

test('unknown data is not a zero customer count and saving an intent does not require fabricated economics', async t => {
  const ui = setup(t,() => ({
    ...response(),quote:{status:'capacity_required',selected:null,options:[],reasons:['capacity_required','price_required']},
    wallet:{spendable_usd:null,launch_limit_remaining_usd:null},diagnostics:['goal_cohort_unavailable','telegram_tariff_incomplete'],
    facts:{period_days:30,goal_count:null,confirmed_telegram_publications:0},
  }));
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.deepEqual([...ui.panel.querySelectorAll('.growth-plan-metrics strong')].map(node=>node.textContent),['—','—','—']);
  assert.match(ui.panel.textContent,/Comparable acquisition and placement observations/);
  assert.match(ui.panel.textContent,/The number of permitted future placements is not established/);
  assert.match(ui.panel.textContent,/Only a partial execution fee is known/);
  assert.equal(ui.$('growth-plan-save').disabled,false);
  assert.ok(ui.panel.querySelector('[data-open-goal]'));
  assert.doesNotMatch(ui.panel.textContent,/0 customers/);
});

function placementResponse({status = 'tracking_required', revision = 0} = {}) {
  const request = {days:30,budget_usd:'120',target_customers:null,max_cac_usd:null};
  const payload = response({revision,request});
  if (status === 'tracking_required') {
    payload.goal_event = payload.goal_revision = null;
  }
  const options = payload.quote.options.map(option => ({
    ...option,expected_customers:null,cac_usd:null,goal_gap:null
  }));
  payload.quote = {status,selected:options[2],options,reasons:[status,'supply_limited']};
  payload.diagnostics.push(status === 'tracking_required' ? 'goal_measurement_required' : 'goal_cohort_unavailable');
  if (revision) payload.current_version.quote = payload.quote;
  return payload;
}

test('Strategy shows channel settings separately from missing product forecast inputs', async t => {
  const ui = setup(t,() => ({
    ...response(),allowed_channels:[],mechanism_supported:false,can_save:false,quote:null,
    diagnostics:['forecast_channels_missing','mechanism_unsupported'],
  }));
  ui.receive('one'); ui.openStrategy(); await tick();
  const info = {projectId:'one',channel:{platform:'TELEGRAM',mode:'AUTO'},automationStatus:'ENABLED',
    reviewPolicy:'REQUIRE_APPROVAL',groupJoins:false};
  ui.emit('channel-launch-state',info);
  ui.emit('channel-launch-state',{...info,projectId:'two',reviewPolicy:'AUTOMATIC',groupJoins:true});
  assert.match(ui.panel.textContent,/Telegram on · each message needs your approval · automatic joins off/);
  assert.match(ui.panel.textContent,/no channel list for the placement forecast/);
  assert.doesNotMatch(ui.panel.textContent,/not selected for this project|currently covers Telegram|automatic approval selected/);
  assert.equal(ui.$('growth-plan-save').disabled,true);
  ui.d.documentElement.lang='ru'; ui.emit('languagechange',{language:'ru'});
  assert.match(ui.panel.textContent,/каждое сообщение требует вашего согласования · автовступления выключены/);
  assert.match(ui.panel.textContent,/нет списка каналов для прогноза/);
  ui.emit('channel-launch-state',{...info,automationUnavailable:true});
  assert.match(ui.panel.textContent,/разрешения неизвестны/);
  assert.doesNotMatch(ui.panel.textContent,/автовступления выключены/);
  assert.deepEqual(ui.calls.map(call => call.method),['GET']);
});

test('a changed Telegram mode invalidates the preview and retains edited budget without submitting it', async t => {
  const ui = setup(t);
  ui.receive('one');
  const state = mode => ui.emit('channel-launch-state',{projectId:'one',channel:{platform:'TELEGRAM',mode}});
  state('RESEARCH_ONLY'); ui.openStrategy(); await tick();
  assert.match(ui.panel.textContent,/Telegram · research only/);
  ui.value('budget','77'); state('OFF'); await tick();
  assert.match(ui.panel.textContent,/Telegram off/);
  assert.doesNotMatch(ui.panel.textContent,/Telegram · research only/);
  assert.equal(ui.$('growth-plan-budget').value,'77');
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.deepEqual(ui.calls.map(call => call.method),['GET','GET']);
});

test('the empty form offers budget planning without blocking on a missing measurement goal', async t => {
  const ui = setup(t,() => ({
    ...placementResponse(),request:{days:30,budget_usd:null,target_customers:null,max_cac_usd:null},
    quote:null,can_save:false,diagnostics:['goal_selection_required','goal_measurement_required',
      'goal_required','target_or_budget_required','product_required']
  }));
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.match(ui.panel.textContent,/Enter a budget, a target, or both/);
  assert.match(ui.panel.textContent,/Review the current product/);
  assert.doesNotMatch(ui.panel.textContent,/Select which result to measure|selected goal is not yet verified/);
  assert.equal(ui.panel.querySelector('.growth-plan-metrics'),null);
});

test('a budget alone shows work, costs and required profiles without manufacturing customers or requiring a goal', async t => {
  const ui = setup(t,call => placementResponse({revision:call.url.endsWith('/growth-plans') ? 1 : 0}));
  ui.receive('one'); ui.openStrategy(); await tick();
  const metrics = () => [...ui.panel.querySelectorAll('.growth-plan-metrics strong')].map(n=>n.textContent);
  assert.deepEqual(metrics(),['40','$80.00','2']);
  assert.match(ui.panel.textContent,/Planned placements/);
  assert.match(ui.panel.textContent,/Budget left: \$40\.00/);
  assert.match(ui.panel.textContent,/To estimate customers and cost per result/);
  assert.match(ui.panel.textContent,/currently available balance is below the proposed spend/);
  assert.doesNotMatch(ui.panel.textContent,/Expected results|Estimated cost per result:|selected goal is not yet verified/);
  assert.deepEqual([...ui.panel.querySelectorAll('tr[data-selected] td')].map(cell=>cell.textContent),['2','40','$80.00']);
  assert.equal(ui.panel.querySelector('.growth-plan-facts dd').textContent,'—');
  ui.calculate(); await tick();
  assert.deepEqual(ui.calls[1].body,{days:30,budget_usd:'120',target_customers:null,max_cac_usd:null});
  ui.save(); await tick();
  assert.deepEqual(ui.calls.map(c=>c.url),['/customer/workspace/one/growth-plan',
    '/customer/workspace/one/growth-plan/preview','/customer/workspace/one/growth-plans']);
  assert.match(ui.panel.textContent,/Placements in saved plan · 40 · \$80\.00/);
  assert.equal(ui.$('growth-plan-save').disabled,true);
  ui.d.documentElement.lang='ru'; ui.emit('languagechange',{language:'ru'});
  assert.match(ui.panel.textContent,/Размещений в сохранённом плане · 40/);
  assert.match(ui.panel.textContent,/Требуется профилей/);
  assert.doesNotMatch(ui.panel.textContent,/Ожидаемые результаты|— результатов/);
});

test('a small sample can support a placement estimate while outcome forecasts remain unavailable', async t => {
  const ui = setup(t,()=>placementResponse({status:'pilot_required'}));
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.match(ui.panel.textContent,/First recorded bot starts/);
  assert.match(ui.panel.textContent,/Tracking is connected/);
  assert.match(ui.panel.textContent,/Planned placements/);
  assert.doesNotMatch(ui.panel.textContent,/Expected results|Comparable acquisition and placement observations/);
});

test('pricing and availability gaps stay unknown and the configured cost ceiling cannot be ignored', async t => {
  const data = placementResponse();
  data.quote = {...data.quote,selected:null,options:[],reasons:['price_required','capacity_required']};
  const ui = setup(t,call => call.method==='GET' ? data : {
    ...data,diagnostics:['configured_max_cac_required','goal_required'],quote:null,can_save:false
  });
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.match(ui.panel.textContent,/A complete price for the planned work is not established/);
  assert.match(ui.panel.textContent,/The number of permitted future placements is not established/);
  assert.deepEqual([...ui.panel.querySelectorAll('.growth-plan-metrics strong')].map(node=>node.textContent),['—','—','—']);
  ui.calculate(); await tick();
  assert.match(ui.panel.textContent,/within the project’s limit/);
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.doesNotMatch(ui.panel.textContent,/Planned placements/);
});

test('a JOIN measurement goal is shown for a group or channel', async t => {
  const ui = setup(t,() => ({...response(),goal_event:'JOIN'}));
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.equal(ui.$('growth-plan-event').textContent,'First recorded joins or subscriptions');
  assert.doesNotMatch(ui.panel.textContent,/Goal not selected/);
  ui.d.documentElement.lang='ru'; ui.emit('languagechange',{language:'ru'});
  assert.equal(ui.$('growth-plan-event').textContent,'Первые зафиксированные вступления или подписки');
});

test('a stale save response forces recalculation and updates expected revision on the next preview', async t => {
  let saves=0;
  const ui = setup(t,call => call.url.endsWith('/growth-plans') && ++saves===1
    ? {status:409,payload:{detail:'conflict'}}
    : response({revision:call.method==='GET'?0:2}));
  ui.receive('one');ui.openStrategy();await tick();
  ui.save();await tick();
  assert.match(ui.$('growth-plan-notice').textContent,/Calculate again/);
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.equal(ui.panel.querySelector('.growth-plan-metrics'),null);
  ui.calculate();await tick();
  assert.equal(ui.$('growth-plan-save').disabled,false);
  ui.save();await tick();
  assert.equal(ui.calls.at(-1).body.expected_revision,2);
});

test('an unconfirmed save retries with the same idempotency key and no second preview', async t => {
  let saves=0;
  const ui = setup(t,call => call.url.endsWith('/growth-plans') && ++saves===1
    ? {status:503,payload:{}}
    : response({revision:call.url.endsWith('/growth-plans') ? 1 : 0}));
  ui.receive('one');ui.openStrategy();await tick();
  ui.save();await tick();
  assert.match(ui.$('growth-plan-notice').textContent,/save could not be confirmed/);
  const original = ui.calls.at(-1).body;
  ui.save();await tick();
  assert.deepEqual(ui.calls.at(-1).body,original);
  assert.equal(ui.calls.length,3);
});

test('late response from another project cannot restore old results or write a plan', async t => {
  let finish;
  const ui=setup(t,call=>call.url.includes('/one/')
    ? new Promise(resolve=>{finish=resolve;}) : response({project:'two',revision:4}));
  ui.receive('one');ui.openStrategy();await tick();
  const switcher=ui.$('project-switcher');switcher.value='two';switcher.dispatchEvent(new ui.w.Event('change',{bubbles:true}));
  assert.equal(ui.panel.querySelector('.growth-plan-metrics'),null);
  ui.receive('two');await tick();
  finish(response());await tick();
  assert.match(ui.panel.textContent,/Saved version 4/);
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.deepEqual(ui.calls.map(c=>c.url),['/customer/workspace/one/growth-plan','/customer/workspace/two/growth-plan']);
});

test('edited inputs invalidate an in-flight preview; same project refresh preserves unsaved inputs', async t => {
  let finish;
  const ui=setup(t,call=>call.url.endsWith('/preview')?new Promise(resolve=>{finish=resolve;}):response());
  ui.receive('one');ui.openStrategy();await tick();
  ui.calculate();await tick();
  ui.value('budget','42');
  finish(response());await tick();
  assert.equal(ui.$('growth-plan-budget').value,'42');
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.equal(ui.panel.querySelector('.growth-plan-metrics'),null);
  ui.emit('workspace-loading',{projectId:'one',refreshing:true});
  ui.receive('one');await tick();
  assert.equal(ui.$('growth-plan-budget').value,'42');
  assert.equal(ui.$('growth-plan-save').disabled,true);
});

test('expiry and lost project access prevent saving stale data, and localization changes labels', async t => {
  const ui=setup(t,()=>({...response(),expires_at:new Date(Date.now()-10).toISOString()}));
  ui.receive('one');ui.openStrategy();await tick();
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.match(ui.panel.textContent,/estimate has expired/);
  ui.d.documentElement.lang='ru';ui.emit('languagechange',{language:'ru'});
  assert.match(ui.panel.textContent,/План привлечения/);
  ui.emit('workspace-refresh-failed',{projectId:'one',accessLost:true});
  assert.equal(ui.panel.hidden,true);
  assert.equal(ui.panel.querySelector('.growth-plan-metrics'),null);
});


test('managed supply only counts the reviewed window even for a monthly request', async t => {
  const data = placementResponse();
  data.diagnostics = ['managed_forecast_only', 'prior_placements_reserved'];
  const ui = setup(t,() => data);
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.match(ui.panel.textContent,/Telegram · up to 24 hours/);
  assert.match(ui.panel.textContent,/Prior placements and reservations/);
  assert.doesNotMatch(ui.panel.textContent,/Telegram · 30 days/);
});

test('charged Telegram fees use the observed amount for the period and keep missing fees distinct from zero', async t => {
  const data = placementResponse();
  data.facts.period_days = 7;
  data.facts.telegram_execution_fee_usd = '9.99';
  data.facts.observed_telegram_execution_fees_usd = '0.001234';
  const ui = setup(t,() => data);
  ui.receive('one'); ui.openStrategy(); await tick();
  const fee = () => ui.panel.querySelector('.growth-plan-fees dd').textContent;
  assert.match(ui.panel.textContent,/Telegram placement fees charged · previous 7 days/);
  assert.equal(fee(),'$0.001234');
  assert.doesNotMatch(ui.panel.textContent,/\$9\.99/);
  data.facts.observed_telegram_execution_fees_usd = null;
  ui.calculate(); await tick();
  assert.equal(fee(),'—');
  data.facts.observed_telegram_execution_fees_usd = '0';
  ui.calculate(); await tick();
  assert.equal(fee(),'$0.00');
  ui.d.documentElement.lang='ru'; ui.emit('languagechange',{language:'ru'});
  assert.match(ui.panel.textContent,/Списанные комиссии за размещения в Telegram · за 7 дн\./);
});

test('an owner pause and invalid goal or cost settings have distinct localized explanations', async t => {
  const ui = setup(t,()=>({
    ...placementResponse(),quote:null,can_save:false,
    diagnostics:['project_paused','goal_selection_invalid','goal_required','goal_selection_required',
      'configured_max_cac_invalid','configured_max_cac_required'],
  }));
  ui.receive('one'); ui.openStrategy(); await tick();
  assert.equal(ui.$('growth-plan-save').disabled,true);
  assert.equal(ui.$('growth-plan-event').textContent,'Goal needs review');
  assert.match(ui.panel.textContent,/The owner paused this project/);
  assert.match(ui.panel.textContent,/Review the saved goal/);
  assert.match(ui.panel.textContent,/Check the maximum cost per result in the project settings/);
  assert.doesNotMatch(ui.panel.textContent,/Select which result to measure|within the project’s limit/);
  ui.d.documentElement.lang='ru'; ui.emit('languagechange',{language:'ru'});
  assert.match(ui.panel.textContent,/Владелец приостановил проект/);
  assert.match(ui.panel.textContent,/проверьте сохранённую цель/);
  assert.match(ui.panel.textContent,/проверьте лимит стоимости результата/);
});
