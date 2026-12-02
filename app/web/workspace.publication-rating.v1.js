(() => {
  const dialog = document.getElementById('publication-rating');
  if (!dialog) return;
  const form = document.getElementById('publication-rating-form');
  const status = document.getElementById('publication-rating-status');
  const published = document.getElementById('publication-rating-text');
  const reload = dialog.querySelector('[data-rating-reload]');
  const submit = form.querySelector('button[type="submit"]');
  const fields = form.elements;
  const workspace = document.getElementById('workspace');
  const switcher = document.getElementById('project-switcher');
  const project = () => switcher?.value || new URLSearchParams(location.search).get('project');
  let selection = null;

  function clearForm() {
    form.reset();
    form.hidden = true;
    published.textContent = '';
    reload.hidden = true;
    status.textContent = '';
  }

  function close() {
    const trigger = selection?.trigger;
    selection = null;
    if (dialog.open) dialog.close();
    clearForm();
    if (trigger?.isConnected && trigger.dataset.ratingProject === project()) trigger.focus();
  }

  function active(record) {
    return selection === record && dialog.open && record.project === project();
  }

  function busy(value, allowTyping = false) {
    for (const control of fields) control.disabled = value && !(allowTyping && noteNames.includes(control.name));
    form.setAttribute('aria-busy', String(value));
  }

  const noteNames = ['comment', 'suggested_text'];

  function draftNotes(record) {
    return Object.fromEntries(noteNames.filter(name =>
      fields[name].value.trim() !== (record.rating?.[name] || '')
    ).map(name => [name, fields[name].value]));
  }

  function enableNotes(record) {
    submit.disabled = form.getAttribute('aria-busy') === 'true' || !record.rating || !Object.keys(draftNotes(record)).length;
  }

  function render(record, result, drafts = {}) {
    record.version = result.content_version;
    record.rating = result.rating;
    published.textContent = result.content_text;
    form.reset();
    if (result.rating) fields.verdict.value = result.rating.verdict;
    for (const name of noteNames) fields[name].value = drafts[name] ?? result.rating?.[name] ?? '';
    form.hidden = false;
    busy(false);
    enableNotes(record);
  }

  async function request(record, body) {
    const path = '/customer/workspace/' + encodeURIComponent(record.project)
      + '/publications/' + encodeURIComponent(record.action) + '/rating';
    const response = await fetch(path, {
      method: body ? 'PUT' : 'GET', cache: 'no-store', credentials: 'same-origin',
      ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    });
    if (!response.ok) {
      const error = new Error('Rating request failed');
      error.status = response.status;
      throw error;
    }
    const result = await response.json();
    if (result.action_id !== record.action || !result.content_version || typeof result.content_text !== 'string')
      throw new Error('Incomplete publication');
    return result;
  }

  function failed(record, error, saving) {
    if (!active(record)) return;
    if ([401, 403, 404].includes(error.status)) {
      clearForm();
      status.textContent = 'This publication is no longer available to this account.';
    } else if (error.status === 409) {
      busy(true);
      status.textContent = 'This publication or its rating changed. Load the latest version to continue.';
      reload.hidden = false;
    } else if (saving) {
      for (const choice of form.querySelectorAll('input[name="verdict"]')) {
        choice.checked = choice.value === record.rating?.verdict;
      }
      busy(false);
      enableNotes(record);
      status.textContent = 'The save could not be confirmed. Try again or load the latest rating.';
      reload.hidden = false;
    } else {
      status.textContent = 'Could not load the publication rating. Try again.';
      reload.hidden = false;
    }
  }

  async function load(record) {
    const drafts = form.hidden ? {} : draftNotes(record);
    busy(true);
    reload.hidden = true;
    status.textContent = 'Loading publication…';
    try {
      const result = await request(record);
      if (!active(record)) return;
      render(record, result, drafts);
      status.textContent = Object.keys(draftNotes(record)).length ? 'Your edited notes are still unsaved.'
        : result.rating ? 'Your saved rating is shown below.' : '';
    } catch (error) {
      failed(record, error, false);
    }
  }

  document.addEventListener('click', event => {
    const trigger = event.target.closest('[data-rate-publication]');
    if (!trigger || !trigger.dataset.ratingProject || trigger.dataset.ratingProject !== project()) return;
    clearForm();
    selection = { action: trigger.dataset.ratePublication, project: project(), trigger };
    if (!dialog.open) dialog.showModal();
    load(selection);
  });
  reload.addEventListener('click', () => { if (selection) load(selection); });
  async function save(withNotes) {
    const record = selection;
    if (!record || !active(record) || form.getAttribute('aria-busy') === 'true'
        || !fields.verdict.value || (withNotes && submit.disabled)) return;
    const body = {
      content_version: record.version, expected_revision: record.rating?.revision ?? null,
      verdict: fields.verdict.value,
    };
    for (const name of noteNames) {
      body[name] = withNotes ? fields[name].value.trim() : record.rating?.[name] || '';
    }
    busy(true, !withNotes);
    reload.hidden = true;
    status.textContent = withNotes ? 'Saving notes…' : 'Saving rating…';
    try {
      const result = await request(record, body);
      if (!active(record)) return;
      render(record, result, withNotes ? {} : draftNotes(record));
      status.textContent = withNotes ? 'Notes saved.' : Object.keys(draftNotes(record)).length
        ? 'Rating saved. Your edited notes are still unsaved.' : 'Rating saved.';
    } catch (error) {
      failed(record, error, true);
    }
  }

  form.addEventListener('change', event => {
    if (event.target.name === 'verdict') save(false);
  });
  form.addEventListener('input', event => {
    if (selection && noteNames.includes(event.target.name)) enableNotes(selection);
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    save(true);
  });

  dialog.querySelector('[data-rating-close]').addEventListener('click', close);
  dialog.addEventListener('cancel', event => { event.preventDefault(); close(); });
  switcher?.addEventListener('change', close, true);
  window.addEventListener('partizan:workspace-loading', event => {
    if (selection && selection.project !== event.detail?.projectId) close();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (selection && event.detail?.projectId === selection.project && event.detail.accessLost) close();
  });
  if (workspace) new MutationObserver(() => {
    if (selection && workspace.classList.contains('hidden')) close();
  }).observe(workspace, {attributes: true, attributeFilter: ['class']});
})();
