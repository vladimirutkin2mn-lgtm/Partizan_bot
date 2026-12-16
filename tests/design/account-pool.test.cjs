const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'), path=require('node:path');
const {JSDOM}=require('jsdom');
const web=path.resolve(__dirname,'../../app/web');
const markup=fs.readFileSync(path.join(web,'index.v2.html'),'utf8');
const script=fs.readFileSync(path.join(web,'account-pool.v1.js'),'utf8');
const auth=fs.readFileSync(path.join(web,'operator-auth.v1.js'),'utf8');
const resultsScript=fs.readFileSync(path.join(web,'results.v1.js'),'utf8');
const base='/v1/operator/pool';
const id1='01000000-0000-4000-8000-000000000001',id2='01000000-0000-4000-8000-000000000002';
const session1='02000000-0000-4000-8000-000000000001',session2='02000000-0000-4000-8000-000000000002';
const attempt='03000000-0000-4000-8000-000000000001';
const phone1='+12025550100',phone2='+12025550101',opKey='synthetic-operator-key';
const sample=phone1+',Example A\n'+phone2+',Example B';
const codeValue='314159',passwordValue='synthetic-password-example';
const iso=(offset=0)=>new Date(Date.now()+offset).toISOString();
const hash='a'.repeat(64);
const row=(id=id1,patch={})=>({id,intake_id:id,revision:0,status:'PENDING',phone_mask:id===id1?'+*******0100':'+*******0101',
  label:id===id1?'Example A':'Example B',application:'integration',role:'SEARCH',...patch});
const session=(id=session1,patch={})=>({id:id1,session_id:id,intake_id:id1,revision:0,
  phone_mask:'+*******0100',application:'integration',role:'SEARCH',status:'ACTIVE',account_status:'NEEDS_SETUP',
  username:null,account_id:'private-account-id',...patch});
const pool=(intakes=[],accounts=[],live=true)=>({applications:[{name:'integration',roles:['SEARCH','PUBLISH'],api_hash:'never-render-provider-hash'}],
  intakes,accounts,live_login_enabled:live});
const preview=(changes={})=>({preview_hash:hash,new_count:2,duplicate_count:0,error_count:0,rows:[
  {...row(),row:1,status:'NEW'},{...row(id2),row:2,status:'NEW'}],...changes});
const tick=()=>new Promise(resolve=>setImmediate(resolve));
async function setup(t,respond,enabled=true){
  const dom=new JSDOM(markup,{url:'https://partizan.test/app',runScripts:'outside-only'});
  t.after(()=>dom.window.close());
  const w=dom.window,d=w.document,$=id=>d.getElementById('account-pool-'+id);
  const trigger=d.getElementById('open-account-pool'),dialog=d.getElementById('account-pool');
  if(enabled) trigger.hidden=false;
  w.Headers=Headers;w.Request=Request;
  dialog.showModal=function(){ this.open=true; };
  dialog.close=function(){ this.open=false;this.dispatchEvent(new w.Event('close')); };
  w.HTMLElement.prototype.scrollIntoView=function(){};
  const calls=[];
  w.fetch=async(url,options={})=>{
    const call={url:String(url),method:options.method||'GET',body:options.body?JSON.parse(options.body):null,
      key:options.headers?.get?.('X-Partizan-Operator-Key')||null,cache:options.cache};
    calls.push(call);
    const value=await respond(call);
    if(value?.http) return {ok:false,status:value.http,json:async()=>value.body||{}};
    return {ok:true,status:200,json:async()=>value};
  };
  w.eval(auth); w.eval(script); await tick();
  d.getElementById('global-operator-key').value=opKey;
  const click=id=>$(id).click(), submit=id=>$(id).requestSubmit();
  const open=async()=>{trigger.click();await tick();};
  return {w,d,$,dialog,trigger,calls,click,submit,open,close:()=>d.getElementById('close-account-pool').click(),
    select:(i=0)=>$('intakes').querySelectorAll('button')[i].click(),
    put:(id,value)=>{$(id).value=value;$(id).dispatchEvent(new w.Event('input',{bubbles:true}));}};
}

test('existing /app results navigation observer converges on locked and unlocked states',async t=>{
  const dom=new JSDOM(markup,{url:'https://partizan.test/app',runScripts:'outside-only'});
  t.after(()=>dom.window.close());
  const w=dom.window,d=w.document,Real=w.MutationObserver;
  // Bound a regression rather than letting a self-triggered observer hang the test process.
  let callbacks=0;
  w.MutationObserver=class extends Real {
    constructor(cb) {
      super((records,observer)=>{
        ++callbacks;
        if(callbacks>20){observer.disconnect();return;}
        cb(records,observer);
      });
    }
  };
  w.eval(resultsScript);await tick();
  const step=d.getElementById('results-step');
  assert.equal(step.disabled,true);
  assert.ok(callbacks<=1,'locked startup observer must settle');
  const before=callbacks;
  w.sessionStorage.setItem('partizan.workspace.v1',JSON.stringify({productId:'synthetic-product',plays:{}}));
  const trigger=d.querySelector('.progress-step[data-step="product"]');
  trigger.classList.add('complete');await tick();
  assert.equal(step.disabled,false);
  assert.ok(callbacks-before<=2,'unlock must settle');
  const after=callbacks;
  w.sessionStorage.removeItem('partizan.workspace.v1');
  trigger.classList.remove('complete');await tick();
  assert.equal(step.disabled,true);
  assert.ok(callbacks-after<=2,'relocking must settle');
});

test('disabled feature has no trigger or transport, enabled pool reads only on explicit open through operator auth',async t=>{
  const disabled=await setup(t,()=>{throw Error('unexpected transport');},false);
  assert.equal(disabled.trigger.hidden,true); disabled.trigger.click();await tick();
  assert.equal(disabled.dialog.open,false);assert.equal(disabled.calls.length,0);
  const ui=await setup(t,()=>pool());
  assert.equal(ui.calls.length,0);
  assert.equal(ui.$('content').hidden,true);
  await ui.open();
  assert.equal(ui.dialog.open,true);
  assert.equal(ui.$('content').hidden,false);
  assert.deepEqual(ui.calls,[{url:base,method:'GET',body:null,key:opKey,cache:'no-store'}]);
  assert.equal(ui.$('application').value,'integration');
  assert.match(ui.dialog.textContent,/Нет заявок/);
  assert.doesNotMatch(ui.dialog.textContent,/never-render-provider-hash/);
});

test('preview masks rows, wipes raw input immediately, import is separate explicit confirmation without login',async t=>{
  let release, imported=false;
  const ui=await setup(t,call=>{
    if(call.url===base) return pool(imported?[row(),row(id2)]:[]);
    if(call.url.endsWith('/import/preview'))return new Promise(resolve=>{release=resolve;});
    if(call.url.endsWith('/import')){imported=true;return {...preview(),imported_count:2};}
    throw Error('Unexpected request');
  });
  await ui.open();ui.put('text',sample);
  ui.submit('import-form');await tick();
  assert.equal(ui.$('text').value,'');
  assert.equal(ui.calls.at(-1).url,base+'/import/preview');
  assert.deepEqual(ui.calls.at(-1).body,{text:sample,application:'integration',role:'SEARCH'});
  release(preview());await tick();
  assert.equal(ui.$('preview-result').hidden,false);
  assert.match(ui.$('preview-summary').textContent,/Новых: 2/);
  assert.match(ui.$('preview-rows').textContent,/\+\*+0100/);
  assert.doesNotMatch(ui.dialog.textContent,new RegExp(phone1.slice(1)));
  assert.equal(ui.calls.filter(c=>c.method==='POST').length,1);
  assert.equal(ui.$('confirm').disabled,false);
  ui.click('confirm');await tick();
  assert.equal(ui.$('text').value,'');assert.equal(ui.$('preview-result').hidden,true);
  const writes=ui.calls.filter(c=>c.method==='POST');
  assert.equal(writes.length,2);
  assert.equal(writes[1].url,base+'/import');
  assert.equal(writes[1].body.text,sample);
  assert.equal(writes[1].body.preview_hash,hash);
  assert.ok(writes[1].body.idempotency_key);
  assert.match(ui.$('notice').textContent,/Создано заявок: 2/);
  assert.match(ui.$('intakes').textContent,/Ожидает входа/);
  assert.equal(ui.w.localStorage.length,0);assert.equal(ui.w.sessionStorage.length,0);
  assert.ok(ui.calls.every(c=>c.key===opKey));
});

test('invalid rows cannot be confirmed and a canceled preview cannot be reused',async t=>{
  let dirty=true;
  const ui=await setup(t,call=>call.method==='GET'?pool():dirty?
    preview({new_count:1,duplicate_count:1,error_count:1,rows:[
      {...row(),status:'NEW',row:1},
      {...row(),status:'DUPLICATE',row:2},
      {row:3,status:'ERROR',phone_mask:phone2,label:'bad@private',error_code:'invalid_phone',raw:sample}]}):
    preview({new_count:1,duplicate_count:1,rows:[{...row(),status:'NEW',row:1},{...row(),status:'DUPLICATE',row:2}]}));
  await ui.open();ui.put('text',sample);ui.submit('import-form');await tick();
  assert.equal(ui.$('confirm').disabled,true);
  assert.match(ui.$('notice').textContent,/Исправьте ошибки/);
  assert.match(ui.$('preview-rows').textContent,/Номер не распознан/);
  assert.doesNotMatch(ui.dialog.textContent,/12025550101|bad@private/);
  ui.click('confirm');await tick();assert.equal(ui.calls.length,2);
  ui.click('discard');assert.equal(ui.$('preview-result').hidden,true);
  dirty=false;ui.put('text',sample);ui.submit('import-form');await tick();
  assert.equal(ui.$('confirm').disabled,false);
  ui.close();assert.equal(ui.$('preview-result').hidden,true);
  await ui.open();assert.equal(ui.$('confirm').disabled,true);
  assert.equal(ui.calls.filter(c=>c.url===base+'/import').length,0);
});

test('individual login progresses from code to required password, clears sensitive fields, and keeps the next intake independent',async t=>{
  let first=row(), registered=false;
  const ui=await setup(t,call=>{
    if(call.url===base)return pool([first,row(id2)],registered?[session()]:[]);
    if(call.url.endsWith('/start')) {
      first=row(id1,{status:'CODE_REQUIRED',revision:2,attempt_id:attempt,expires_at:iso(120000)});
      return first;
    }
    if(call.url.endsWith('/verify-code')){
      first={...first,status:'PASSWORD_REQUIRED',revision:4};
      return first;
    }
    if(call.url.endsWith('/verify-password')){
      first={...first,status:'AUTHORIZED',revision:6,attempt_id:null};registered=true;return first;
    }
    throw Error('unexpected route');
  });
  await ui.open();
  assert.equal(ui.$('code-form').hidden,true);assert.equal(ui.$('password-form').hidden,true);
  ui.select(0);
  assert.equal(ui.calls.length,1);
  ui.click('start');await tick();
  const start=ui.calls.at(-1);
  assert.equal(start.url,base+'/intakes/'+id1+'/start');
  assert.equal(start.body.expected_revision,0);assert.ok(start.body.idempotency_key);
  assert.equal(ui.$('code-form').hidden,false);assert.equal(ui.$('password-form').hidden,true);
  ui.put('code',codeValue);ui.submit('code-form');await tick();
  assert.equal(ui.$('code').value,'');assert.equal(ui.$('code-form').hidden,true);
  assert.deepEqual(ui.calls.at(-1).body,{expected_revision:2,attempt_id:attempt,code:codeValue});
  assert.equal(ui.$('password-form').hidden,false);
  ui.put('password',passwordValue);ui.submit('password-form');await tick();
  assert.equal(ui.$('password').value,'');assert.equal(ui.$('password-form').hidden,true);
  const writes=ui.calls.filter(c=>c.method==='POST');
  assert.deepEqual(writes.map(c=>c.url),['start','verify-code','verify-password'].map(op=>base+'/intakes/'+id1+'/'+op));
  assert.deepEqual(writes[2].body,{expected_revision:4,attempt_id:attempt,password:passwordValue});
  assert.match(ui.$('sessions').textContent,/Профиль требует настройки/);
  assert.doesNotMatch(ui.dialog.textContent,/private-account-id|314159|synthetic-password-example|03000000/);
  ui.select(1);
  assert.equal(ui.$('start').hidden,false);assert.equal(ui.$('code-form').hidden,true);assert.equal(ui.$('password-form').hidden,true);
  assert.match(ui.$('login-title').textContent,/0101/);
  assert.equal(ui.calls.filter(c=>c.method==='POST').length,3);
});

test('verification error and changed attempt re-read only, clear secret and require separate next action',async t=>{
  let first=row(id1,{status:'CODE_REQUIRED',revision:2,attempt_id:attempt,expires_at:iso(60000)});
  const ui=await setup(t,call=>{
    if(call.method==='GET')return pool([first,row(id2)]);
    first={...first,status:'RECONCILIATION_REQUIRED',revision:3,error_code:'RECONCILIATION_REQUIRED'};
    return {http:409,body:{detail:{code:'RECONCILIATION_REQUIRED',message:passwordValue}}};
  });
  await ui.open();ui.select();
  ui.put('code',codeValue);ui.submit('code-form');await tick();
  assert.equal(ui.$('code').value,'');
  assert.equal(ui.$('password-form').hidden,true);
  assert.match(ui.$('login-title').textContent,/Требуется сверка входа/);
  assert.match(ui.$('notice').textContent,/Требуется ручная сверка/);
  assert.equal(ui.$('start').hidden,true);
  assert.doesNotMatch(ui.dialog.textContent,/314159|synthetic-password-example/);
  assert.equal(ui.calls.filter(c=>c.method==='POST').length,1);
});

test('expired attempt cannot verify; only explicit expiry transition and no automatic new code',async t=>{
  let first=row(id1,{status:'CODE_REQUIRED',revision:2,attempt_id:attempt,expires_at:iso(-1000)});
  const ui=await setup(t,call=>{
    if(call.method==='GET')return pool([first]);
    first={...first,status:'EXPIRED',revision:3,attempt_id:null};
    return {http:409,body:{detail:{code:'CODE_EXPIRED'}}};
  });
  await ui.open();ui.select();
  assert.equal(ui.$('code-form').hidden,true);
  assert.match(ui.$('start').textContent,/Проверить срок/);
  assert.equal(ui.calls.length,1);
  ui.click('start');await tick();
  assert.equal(ui.calls.filter(c=>c.method==='POST').length,1);
  assert.match(ui.$('start').textContent,/Запросить код/);
  assert.match(ui.$('login-title').textContent,/Срок попытки истёк/);
});

test('live login flag disables login and rechecks while allowing imports; active session recheck has no code',async t=>{
  const inactive=await setup(t,()=>pool([row()],[session()],false));
  await inactive.open();inactive.select();
  assert.match(inactive.$('state').textContent,/Доступен только импорт/);
  assert.equal(inactive.$('preview').disabled,false);
  assert.equal(inactive.$('start').hidden,true);
  assert.equal(inactive.$('sessions').querySelectorAll('button').length,0);
  const ui=await setup(t,call=>call.method==='GET'?pool([row()],[session(),session(session2,{status:'REVOKED'})]):session(session1,{status:'CHECK_REQUIRED',revision:1,
    error_code:'PROVIDER_UNAVAILABLE',retry_after:iso(60000)}));
  await ui.open();
  assert.equal(ui.$('sessions').querySelectorAll('button').length,1);
  ui.$('sessions').querySelector('button').click();await tick();
  assert.deepEqual(ui.calls.at(-1).body,{expected_revision:0});
  assert.equal(ui.calls.at(-1).url,base+'/sessions/'+session1+'/recheck');
  assert.equal(ui.$('sessions').querySelectorAll('button').length,0);
  assert.match(ui.$('sessions').textContent,/Следующая проверка после/);
});

test('expired CHECKING lease needs explicit state recovery, then a separate recheck',async t=>{
  let current=session(session1,{status:'CHECKING',revision:3,check_started_at:iso(-150000)});
  const ui=await setup(t,call=>{
    if(call.method==='GET')return pool([],[current,session(session2,{status:'CHECKING',check_started_at:iso()})]);
    current={...current,status:'CHECK_REQUIRED',revision:4,error_code:'PROVIDER_UNAVAILABLE'};
    return {http:409,body:{detail:{code:'STALE_REVISION'}}};
  });
  await ui.open();
  let buttons=[...ui.$('sessions').querySelectorAll('button')];
  assert.equal(buttons.length,1);
  assert.match(buttons[0].textContent,/Уточнить состояние проверки/);
  assert.equal(ui.calls.length,1);
  buttons[0].click();await tick();
  assert.equal(ui.calls.filter(c=>c.method==='POST').length,1);
  buttons=[...ui.$('sessions').querySelectorAll('button')];
  assert.equal(buttons.length,1);
  assert.match(buttons[0].textContent,/Перепроверить сессию/);
});

test('same-phone active login and application change errors are readable without exposing identifiers',async t=>{
  let err='PHONE_LOGIN_IN_PROGRESS';
  const ui=await setup(t,call=>call.method==='GET'?pool([row()]):{http:409,body:{detail:{code:err,message:phone1}}});
  await ui.open();ui.select();ui.click('start');await tick();
  assert.match(ui.$('notice').textContent,/идёт вход другой роли/);
  err='APPLICATION_CHANGED';ui.click('start');await tick();
  assert.match(ui.$('notice').textContent,/Конфигурация приложения изменилась/);
  assert.doesNotMatch(ui.dialog.textContent,/12025550100/);
});

test('changed or removed application configuration blocks actions on legacy intakes and sessions',async t=>{
  const ui=await setup(t,()=>pool([row(id1,{application_current:false}),row(id2,{status:'CODE_REQUIRED',application_current:false,
    attempt_id:attempt,expires_at:iso(60000)})],[session(session1,{application_current:false})]));
  await ui.open();
  assert.match(ui.$('intakes').textContent,/Конфигурация приложения изменилась/);
  assert.match(ui.$('sessions').textContent,/Конфигурация приложения изменилась/);
  assert.equal(ui.$('sessions').querySelectorAll('button').length,0);
  ui.select(0);assert.equal(ui.$('start').hidden,true);
  ui.select(1);assert.equal(ui.$('code-form').hidden,true);
  assert.equal(ui.$('password-form').hidden,true);
  assert.equal(ui.calls.length,1);
});

test('authorization errors and late replies do not restore old masked or sensitive content',async t=>{
  let complete, round=0;
  const ui=await setup(t,()=>{
    ++round;
    if(round===1)return new Promise(resolve=>{complete=resolve;});
    if(round===2)return {http:401,body:{detail:sample}};
    return pool([row(id2)]);
  });
  ui.trigger.click();await tick();ui.close();
  await ui.open();
  assert.equal(ui.$('content').hidden,true);
  assert.match(ui.$('notice').textContent,/ключ оператора/);
  complete(pool([row()]));await tick();
  assert.equal(ui.$('content').hidden,true);
  assert.doesNotMatch(ui.dialog.textContent,/Example A|12025550100/);
  ui.close();await ui.open();
  assert.match(ui.$('intakes').textContent,/Example B/);
  ui.d.getElementById('global-operator-key').dispatchEvent(new ui.w.Event('input',{bubbles:true}));
  assert.equal(ui.dialog.open,false);assert.equal(ui.$('content').hidden,true);
  assert.equal(ui.$('intakes').textContent,'');
});

test('503 on login removes previously displayed masked data, secrets and editable controls',async t=>{
  const ui=await setup(t,call=>call.method==='GET'?pool([row()]):{http:503,body:{detail:{code:'LIVE_LOGIN_DISABLED',phone:phone1}}});
  await ui.open();ui.select();ui.click('start');await tick();
  assert.equal(ui.$('content').hidden,true);
  assert.equal(ui.$('intakes').textContent,'');
  assert.equal(ui.$('login-title').textContent,'');
  assert.match(ui.$('notice').textContent,/отключён или временно недоступен/);
  assert.doesNotMatch(ui.dialog.textContent,/12025550100/);
});
