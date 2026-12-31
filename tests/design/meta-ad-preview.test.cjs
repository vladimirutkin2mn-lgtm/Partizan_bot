const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const web = path.resolve(__dirname, '../../app/web');
const source = fs.readFileSync(path.join(web, 'workspace.meta-ad-preview.v1.js'), 'utf8');
const page = fs.readFileSync(path.join(web, 'workspace.v1.html'), 'utf8');
const base = '/customer/workspace/project-1/meta/ad-preview';
const draft = {
  project_id: 'project-1', version: 'v1', primary_text: 'A real product <script>', headline: 'Demo bot',
  cta_type: 'LEARN_MORE', image_url: '/v1/public/creative-blobs/test-1',
  destination_url: 'https://t.me/example_bot', feedback: null,
};
const settle = () => new Promise(resolve => setImmediate(resolve));

function setup(t, respond) {
  const dom = new JSDOM(page, {url: 'https://partizan.test/workspace?project=project-1', runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  const w = dom.window;
  const d = w.document;
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  const calls = [];
  w.fetch = async (url, opts) => {
    const call = {url, method: opts.method, body: opts.body && JSON.parse(opts.body)};
    calls.push(call);
    const result = await respond(call);
    const status = result?.error || 200;
    return {ok: status === 200, status, json: async () => structuredClone(result)};
  };
  w.eval(source);
  const trigger = d.createElement('button');
  trigger.dataset.metaAdPreview = 'prepare';
  trigger.dataset.previewProject = 'project-1';
  d.body.append(trigger);
  return {w, d, dialog: d.getElementById('meta-ad-preview'), trigger, calls};
}

test('Meta preview opens an existing creative and saves optional feedback against its rendered version', async t => {
  const ui = setup(t, c => c.method === 'POST' ? c.body : {...draft, feedback: 'A prior note'});
  ui.trigger.click(); await settle();
  const card = ui.dialog.querySelector('article');
  assert.equal(card.hidden, false);
  assert.equal(card.querySelector('p').textContent, draft.primary_text);
  assert.equal(card.querySelector('script'), null);
  assert.equal(card.querySelector('img').src, 'https://partizan.test' + draft.image_url);
  assert.equal(card.querySelector('a').textContent, 'Learn more');
  assert.equal(card.querySelector('a').href, draft.destination_url);
  assert.equal(ui.dialog.querySelector('details').open, false);
  assert.deepEqual(ui.calls, [{url: base, method: 'GET', body: undefined}]);
  const form = ui.dialog.querySelector('form');
  const note = form.elements.feedback;
  assert.equal(note.value, 'A prior note');
  note.value = 'Make the heading shorter';
  note.dispatchEvent(new ui.w.Event('input', {bubbles: true}));
  form.requestSubmit(); await settle();
  assert.deepEqual(ui.calls.at(-1), {url: base + '/feedback', method: 'POST', body: {version: 'v1', feedback: note.value}});
  assert.match(ui.dialog.textContent, /Feedback saved/);
});

for (const direct of [true, false]) {
  test(`Meta feedback focuses and reveals the form once via ${direct ? 'direct link' : 'preview disclosure'}`, async t => {
    const ui = setup(t, () => draft);
    const details = ui.dialog.querySelector('details');
    const form = details.querySelector('form');
    const note = form.elements.feedback;
    let reveals = 0;
    form.scrollIntoView = () => { reveals++; };
    const toggled = new Promise(resolve => details.addEventListener('toggle', resolve, {once: true}));
    ui.trigger.dataset.metaAdPreview = 'view';
    if (direct) ui.trigger.dataset.previewFeedback = '';
    ui.trigger.click();
    if (!direct) {
      await settle();
      assert.equal(details.open, false);
      assert.equal(reveals, 0);
      details.querySelector('summary').click();
    }
    await toggled;
    assert.equal(ui.d.activeElement, note);
    assert.equal(reveals, 1);
    assert.equal(form.querySelector('button').disabled, true);
    const feed = ui.dialog.querySelector('[data-preview-feed=FACEBOOK]');
    feed.focus();
    feed.click();
    ui.dialog.querySelector('img').dispatchEvent(new ui.w.Event('load'));
    await settle();
    assert.equal(ui.d.activeElement, feed);
    assert.equal(reveals, 1);
    ui.dialog.dispatchEvent(new ui.w.Event('cancel', {cancelable: true}));
    assert.equal(ui.d.activeElement, ui.trigger);
    assert.deepEqual(ui.calls, [{url: base, method: 'GET', body: undefined}]);
  });
}

test('Viewing a missing draft only prepares when explicitly enabled and the returned project must match', async t => {
  const ui = setup(t, c => c.method === 'GET' ? null : {...draft, project_id: 'another-project'});
  ui.trigger.dataset.metaAdPreview = 'view';
  ui.trigger.click(); await settle();
  assert.deepEqual(ui.calls.map(c => c.method), ['GET']);
  assert.equal(ui.dialog.querySelector('article').hidden, true);
  ui.dialog.querySelector('[data-preview-close]').click();
  ui.trigger.dataset.metaAdPreview = 'prepare';
  ui.trigger.click(); await settle();
  assert.deepEqual(ui.calls.map(c => c.method), ['GET', 'GET', 'POST']);
  assert.equal(ui.dialog.querySelector('article').hidden, true);
  assert.equal(ui.dialog.querySelector('img').hasAttribute('src'), false);
});

test('Meta preview rejects unsafe destinations, ignores late project reads and reloads a changed feedback version', async t => {
  let payload = {...draft, destination_url: 'javascript:alert(1)'};
  const ui = setup(t, c => c.method === 'POST' ? {error:409} : payload);
  ui.trigger.click(); await settle();
  assert.equal(ui.dialog.querySelector('article').hidden, true);
  assert.equal(ui.dialog.querySelector('a').hasAttribute('href'), false);
  payload = draft;
  ui.dialog.querySelector('[data-preview-retry]').click(); await settle();
  const note = ui.dialog.querySelector('textarea');
  note.value = 'Needs work';
  note.dispatchEvent(new ui.w.Event('input', {bubbles: true}));
  ui.dialog.querySelector('form').requestSubmit(); await settle();
  assert.match(ui.dialog.textContent, /draft changed/i);
  assert.equal(ui.dialog.querySelector('[data-preview-retry]').hidden, false);
  let finish;
  payload = new Promise(resolve => { finish = resolve; });
  ui.dialog.querySelector('[data-preview-retry]').click();
  ui.w.dispatchEvent(new ui.w.CustomEvent('partizan:workspace-loading', {detail: {projectId:'other'}}));
  finish(draft); await settle();
  assert.equal(ui.dialog.open, false);
  assert.equal(ui.dialog.querySelector('article').hidden, true);
});


test('Meta draft discloses missing placements and saves feedback to the displayed version', async t => {
  const ui = setup(t, () => ({
    ...draft, destination_url:'https://t.me/+private-test-invite',
    destination_summary:{kind:'invite', address:null}, placement:null,
  }));
  const requests = [];
  ui.w.addEventListener('partizan:manage-channel', event => requests.push(event.detail.platform));
  ui.trigger.dataset.metaAdPreview = 'view';
  ui.trigger.click(); await settle();
  const info = ui.dialog.querySelector('[data-preview-info]');
  assert.match(info.textContent, /Draft/);
  assert.match(info.textContent, /Not selected/);
  assert.equal(info.querySelector('[data-preview-detail=version]').textContent, draft.version);
  assert.match(ui.dialog.querySelector('details').textContent, /saved with this version/);
  assert.match(ui.dialog.querySelector('[data-preview-field=destination]').textContent, /Telegram invite link/);
  assert.doesNotMatch(ui.dialog.textContent, /private-test-invite/);
  ui.dialog.querySelector('[data-preview-placements]').click();
  assert.equal(ui.dialog.open, false);
  assert.deepEqual(requests, ['INSTAGRAM']);
  assert.deepEqual(ui.calls, [{url:base, method:'GET', body:undefined}]);
});
