(() => {
  const dialog = document.getElementById('meta-ad-preview');
  if (!dialog) return;
  const card = dialog.querySelector('article');
  const scrollport = dialog.querySelector('[data-preview-scroll]');
  const info = dialog.querySelector('[data-preview-info]');
  const placementControl = dialog.querySelector('[data-preview-placements]');
  const previewNote = dialog.querySelector('[data-preview-note]');
  const tr = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
  const placements = {FACEBOOK:'Facebook', INSTAGRAM:'Instagram', BOTH:'Facebook + Instagram'};

  const feeds = dialog.querySelector('[data-preview-feeds]');
  const imageError = card.querySelector('[data-preview-image-error]');
  const picture = card.querySelector('img');
  function previewFeed(feed) {
    card.dataset.feed = feed;
    for (const button of feeds.querySelectorAll('button')) {
      button.setAttribute('aria-pressed', String(button.dataset.previewFeed === feed));
    }
  }
  feeds.addEventListener('click', event => {
    const button = event.target.closest('[data-preview-feed]');
    if (button) previewFeed(button.dataset.previewFeed);
  });
  picture.addEventListener('error', () => {
    if (!picture.hasAttribute('src') || !current) return;
    picture.hidden = true;
    imageError.hidden = false;
    retry.hidden = false;
    keepFocusedFeedbackVisible();
  });
  picture.addEventListener('load', keepFocusedFeedbackVisible);
  const status = dialog.querySelector('[role="status"]');
  const retry = dialog.querySelector('[data-preview-retry]');
  const notes = dialog.querySelector('details');
  const form = notes.querySelector('form');
  const note = form.elements.feedback;
  const save = form.querySelector('button');
  const switcher = document.getElementById('project-switcher');
  const project = () => switcher?.value || new URLSearchParams(location.search).get('project');
  let current = null;

  function clear() {
    feeds.hidden = imageError.hidden = card.hidden = notes.hidden = retry.hidden = info.hidden = previewNote.hidden = placementControl.hidden = true;
    for (const node of info.querySelectorAll('[data-preview-detail]')) node.textContent = '';
    notes.open = false;
    card.querySelector('img').removeAttribute('src');
    card.querySelector('a').removeAttribute('href');
    for (const node of card.querySelectorAll('[data-preview-field]')) node.textContent = '';
    note.value = '';
    status.textContent = '';
    scrollport.scrollTop = 0;
  }

  function close() {
    const opener = current?.opener;
    current = null;
    if (dialog.open) dialog.close();
    clear();
    if (opener?.isConnected && opener.dataset.previewProject === project()) opener.focus();
  }

  const active = record => current === record && dialog.open && record.project === project();

  // The top-layer dialog has its own scrollport. Moving focus alone is not
  // sufficient when the preview has expanded (or its image loads late).
  // Reveal the whole form if it fits; otherwise prioritize the text field.
  function revealFeedback() {
    if (!current || notes.hidden || !notes.open || !scrollport.clientHeight || !active(current)) return;
    const top = scrollport.getBoundingClientRect().top + scrollport.clientTop + 8;
    const bottom = top + scrollport.clientHeight - 16;
    const bounds = form.getBoundingClientRect();
    const target = bounds.height <= bottom - top ? bounds : note.getBoundingClientRect();
    if (target.top < top || target.height > bottom - top) scrollport.scrollTop += target.top - top;
    else if (target.bottom > bottom) scrollport.scrollTop += target.bottom - bottom;
  }
  function keepFocusedFeedbackVisible() {
    if (notes.contains(document.activeElement)) revealFeedback();
  }
  notes.addEventListener('toggle', revealFeedback);
  window.addEventListener('resize', keepFocusedFeedbackVisible);
  window.visualViewport?.addEventListener('resize', keepFocusedFeedbackVisible);

  async function request(record, suffix = '', method = 'GET', body) {
    const response = await fetch('/customer/workspace/' + encodeURIComponent(record.project) + '/meta/ad-preview' + suffix, {
      credentials: 'same-origin', cache: 'no-store', method,
      ...(body && {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
    });
    if (!response.ok) {
      const error = new Error('Preview request failed');
      error.status = response.status;
      if (response.status === 409) {
        const payload = await response.json().catch(() => null);
        if (typeof payload?.detail === 'string') error.detail = payload.detail;
      }
      throw error;
    }
    return response.json();
  }

  function webUrl(value, base) {
    if (!value) throw new Error('Missing URL');
    const url = new URL(value, base);
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) throw new Error('Invalid URL');
    return url.href;
  }

  function renderInfo(record) {
    const placement = placements[record.placement];
    info.querySelector('[data-preview-detail="placement"]').textContent = placement
      || tr('Not selected', 'Не выбраны');
    info.querySelector('[data-preview-detail="version"]').textContent = record.version.slice(0, 8);
    info.hidden = previewNote.hidden = false;
    placementControl.hidden = Boolean(placement);
    card.querySelector('[data-preview-field="destination"]').textContent = record.destination?.kind === 'invite'
      ? tr('Telegram invite link', 'Приглашение в Telegram')
      : record.destination?.address || record.destinationHost;
  }

  function render(record, result) {
    if (!result || result.project_id !== record.project || typeof result.version !== 'string' || !result.version
        || !result.headline
        || !result.primary_text || result.cta_type !== 'LEARN_MORE') throw new Error('Incomplete ad');
    const destination = webUrl(result.destination_url);
    const image = webUrl(result.image_url, location.origin);
    record.version = result.version;
    record.feedback = result.feedback || '';
    for (const [field, value] of [['text', result.primary_text], ['headline', result.headline]]) {
      const node = card.querySelector('[data-preview-field="' + field + '"]');
      node.setAttribute('data-i18n-ignore', ''); node.textContent = value;
    }
    record.placement = result.placement;
    record.destination = result.destination_summary;
    record.destinationHost = new URL(destination).hostname;
    renderInfo(record);
    previewFeed(record.placement === 'FACEBOOK' ? 'FACEBOOK' : 'INSTAGRAM');
    feeds.hidden = picture.hidden = false;
    picture.src = image;
    card.querySelector('a').href = destination;
    card.hidden = notes.hidden = false;
    note.value = record.feedback;
    note.disabled = false;
    save.disabled = true;
    status.textContent = '';
    if (record.opener.hasAttribute('data-preview-feedback')) {
      notes.open = true;
      note.focus({preventScroll: true});
      revealFeedback();
    }
  }

  async function load(record) {
    clear();
    status.textContent = 'Reading ad preview…';
    try {
      let result = await request(record);
      if (!active(record)) return;
      if (!result && record.canPrepare) {
        status.textContent = 'Preparing your ad…';
        result = await request(record, '', 'POST');
      }
      if (!active(record)) return;
      if (!result) {
        status.textContent = record.canPrepare
          ? 'Turn on Meta in Channels to prepare an ad.'
          : 'This saved draft is no longer available. Open Meta settings to review the current draft.';
        placementControl.hidden = record.canPrepare;
        return;
      }
      render(record, result);
    } catch (error) {
      if (!active(record)) return;
      status.textContent = [401, 403, 404].includes(error.status)
        ? 'This preview is unavailable for this project.' : error.detail || 'Could not load the ad preview.';
      retry.hidden = [401, 403, 404].includes(error.status);
    }
  }

  document.addEventListener('click', event => {
    const opener = event.target.closest('[data-meta-ad-preview]');
    if (!opener || !opener.dataset.previewProject || opener.dataset.previewProject !== project()) return;
    current = {opener, project: project(), canPrepare: opener.dataset.metaAdPreview === 'prepare'};
    if (!dialog.open) dialog.showModal();
    load(current);
  });
  retry.addEventListener('click', () => { if (current) load(current); });
  placementControl.addEventListener('click', () => {
    close();
    window.dispatchEvent(new CustomEvent('partizan:manage-channel', {detail:{platform:'INSTAGRAM', focus:'placements'}}));
  });
  window.addEventListener('partizan:languagechange', () => {
    if (current?.version && active(current) && !info.hidden) renderInfo(current);
  });

  note.addEventListener('input', () => {
    save.disabled = !note.value.trim() || note.value.trim() === current?.feedback;
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const record = current;
    if (!record || !active(record) || !record.version || save.disabled) return;
    const feedback = note.value.trim();
    save.disabled = note.disabled = true;
    status.textContent = 'Saving feedback…';
    try {
      const result = await request(record, '/feedback', 'POST', {version: record.version, feedback});
      if (!active(record)) return;
      if (result.version !== record.version || result.feedback !== feedback) throw new Error('Unconfirmed feedback');
      record.feedback = note.value = result.feedback;
      note.disabled = false;
      status.textContent = 'Feedback saved for this ad.';
    } catch (error) {
      if (!active(record)) return;
      if ([401, 403, 404].includes(error.status)) {
        close();
      } else if (error.status === 409) {
        status.textContent = 'The draft changed. Reload it before sending feedback.';
        retry.hidden = false;
      } else {
        save.disabled = note.disabled = false;
        status.textContent = 'Could not confirm your feedback. Try again.';
      }
    }
  });
  dialog.querySelector('[data-preview-close]').addEventListener('click', close);
  dialog.addEventListener('cancel', event => { event.preventDefault(); close(); });
  switcher?.addEventListener('change', close, true);
  window.addEventListener('partizan:workspace-loading', event => {
    if (current && current.project !== event.detail?.projectId) close();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (current && current.project === event.detail?.projectId && event.detail.accessLost) close();
  });
  const workspace = document.getElementById('workspace');
  if (workspace) new MutationObserver(() => {
    if (current && workspace.classList.contains('hidden')) close();
  }).observe(workspace, {attributes: true, attributeFilter: ['class']});
})();
