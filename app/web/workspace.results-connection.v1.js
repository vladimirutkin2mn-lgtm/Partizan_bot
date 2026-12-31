/* Optional first-party result reporting in the customer Results tab. */
(() => {
  const $ = id => document.getElementById(id);
  const card = $('results-connection');
  if (!card) return;
  const goals = {
    website: {SIGNUP: 'Sign-up', ACTIVATED: 'First activation', PAID: 'Payment'},
    bot: {BOT_START: 'Bot start', ACTIVATED: 'First activation', PAID: 'Payment'},
    group: {JOIN: 'Group join'},
    channel: {JOIN: 'Channel subscription'},
  };
  const assets = {website: 'Website', bot: 'Telegram bot', group: 'Telegram group', channel: 'Telegram channel'};
  const assetTranslations = {website:'Сайт', bot:'Telegram-бот', group:'Группа Telegram', channel:'Канал Telegram'};
  const goalTranslations = {
    SIGNUP:'Регистрация', ACTIVATED:'Первая активация', PAID:'Оплата',
    BOT_START:'Запуск бота', JOIN:'Вступление',
  };
  const tr = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;

  const getProject = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  const workspace = $('workspace'), root = $('results-performance'), activity = root.closest('[data-tab-panel]');
  const visible = () => !workspace.classList.contains('hidden') && !activity.classList.contains('hidden') && !root.hasAttribute('data-design-hidden');
  const summary = message => { $('rc-summary').textContent = message; };
  const notice = message => { $('rc-notice').textContent = message; };
  const date = value => {
    const timestamp = new Date(value);
    return value && Number.isFinite(timestamp.getTime())
      ? timestamp.toLocaleString(tr('en-GB', 'ru-RU'), {dateStyle:'medium', timeStyle:'short', timeZone:'UTC'}) + ' UTC' : '';
  };
  const projectUrl = project => project?.product_link || project?.reference_url || project?.website_url || '';
  function defaultAsset(project) {
    const value = projectUrl(project);
    try {
      const url = new URL(value);
      if (['t.me','telegram.me'].includes(url.hostname)) return /^\/[A-Za-z0-9_]+bot\/?$/i.test(url.pathname) ? 'bot' : '';
    } catch { /* Projects can begin with a description alone. */ }
    if (project?.project_type === 'TELEGRAM_COMMUNITY' || project?.source_type === 'TELEGRAM') return '';
    if (['WEBSITE','PRODUCT_PAGE'].includes(project?.source_type) || project?.project_type === 'WEBSITE_PRODUCT') return 'website';
    return value && !project?.source_type ? 'website' : '';
  }

  let project = null, saved = null, loading = false, epoch = 0, connectorVersion = 0, attempted = false;

  function describeDestination(value) {
    try {
      const url = new URL(value);
      if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) return null;
      if (!['t.me', 'www.t.me', 'telegram.me', 'www.telegram.me'].includes(url.hostname)) {
        return {kind:'website', address:url.hostname};
      }
      if (/^\/(?:\+|joinchat\/)/i.test(url.pathname)) return {kind:'invite'};
      const handle = url.pathname.match(/^\/([A-Za-z][A-Za-z0-9_]{3,31})\/?$/);
      return handle
        ? {kind:/bot$/i.test(handle[1]) ? 'bot' : 'telegram', address:'t.me/' + handle[1]}
        : {kind:'telegram', address:'t.me'};
    } catch { return null; }
  }

  function destinationLabel(destination) {
    if (destination?.kind === 'invite') return tr('Telegram invite link', 'Приглашение в Telegram');
    return destination?.address || tr('Link unavailable', 'Ссылка недоступна');
  }

  function goalMismatch(product, draft, connection) {
    if (!connection.asset_type) return '';
    const target = draft || product;
    if (!target) return '';
    if (connection.asset_type === 'website' && target.kind !== 'website') {
      return draft ? tr(
        'The Meta draft leads to Telegram. Review whether website tracking is the intended goal for this placement.',
        'Черновик Meta ведёт в Telegram. Проверьте, подходит ли текущая цель на сайте для этого размещения.',
      ) : tr(
        'The product link leads to Telegram. Review the website goal and the product link before measuring results.',
        'Ссылка на продукт ведёт в Telegram. Проверьте цель на сайте и ссылку на продукт перед измерением результатов.',
      );
    }
    const selectedBot = describeDestination(connection.bot_url);
    if (connection.asset_type === 'bot' && target.kind === 'bot' && selectedBot?.kind === 'bot'
        && selectedBot.address.toLowerCase() !== target.address?.toLowerCase()) {
      return draft ? tr(
        'The Meta draft opens a different bot from the saved measurement goal. Review both links before using the draft.',
        'Черновик Meta открывает другого бота. Сверьте его ссылку с сохранённой целью перед использованием объявления.',
      ) : tr(
        'The product link opens a different bot from the saved measurement goal. Review both links.',
        'Ссылка на продукт открывает другого бота. Сверьте её с сохранённой целью.',
      );
    }
    if (!draft && (connection.asset_type === 'bot' && target.kind !== 'bot'
        || ['channel', 'group'].includes(connection.asset_type) && ['bot', 'website'].includes(target.kind))) {
      return tr(
        'Check the product link against the saved Telegram goal.',
        'Сверьте ссылку на продукт с сохранённой целью в Telegram.',
      );
    }
    if (draft && (connection.asset_type === 'bot' && draft.kind !== 'bot'
        || ['channel', 'group'].includes(connection.asset_type) && ['bot', 'website'].includes(draft.kind))) {
      return tr(
        'Check the destination of the Meta draft against the saved Telegram goal before using the draft.',
        'Перед использованием черновика Meta сверьте его назначение с сохранённой целью Telegram.',
      );
    }
    return '';
  }

  // Connection events include earlier periods and goals outside the report's
  // metric set. Show the goal without treating those events as period results.
  function overviewGoal(status, review = false) {
    const label = $('overview-goal-status');
    if (!label) return;
    label.textContent = status;
    label.nextElementSibling.textContent = review
      ? tr('Review goal →', 'Проверить цель →') : tr('Tracking details →', 'Об отслеживании →');
  }

  function presentScope() {
    const alert = $('workspace-goal-warning');
    alert.hidden = true;
    alert.querySelector('p').textContent = '';
    $('project-route').hidden = true;
    for (const id of ['project-safe-destination', 'project-measurement', 'project-measurement-status']) $(id).textContent = '';
    const scope = $('rc-scope');
    scope.hidden = !saved?.product_id;
    const warning = $('rc-summary-warning');
    warning.hidden = true;
    warning.textContent = '';
    const openMeta = $('rc-open-meta');
    const metaDraft = saved?.meta_draft_destination;
    const staleDraft = saved?.meta_draft_requires_review;
    openMeta.hidden = scope.hidden || (!metaDraft && !staleDraft);
    if (!scope.hidden && metaDraft) {
      openMeta.dataset.metaAdPreview = 'view';
      openMeta.dataset.previewProject = project.project_id;
    } else {
      delete openMeta.dataset.metaAdPreview;
      delete openMeta.dataset.previewProject;
    }
    openMeta.textContent = staleDraft ? tr('Open Meta settings', 'Открыть настройки Meta')
      : tr('Open Meta draft', 'Открыть черновик Meta');
    if (scope.hidden) {
      overviewGoal(!saved && attempted ? tr('Goal unavailable.', 'Цель недоступна.') : '');
      return;
    }
    const product = saved.product_destination || describeDestination(projectUrl(project));
    $('rc-product-link').textContent = destinationLabel(product);
    $('rc-meta-draft').hidden = !metaDraft && !staleDraft;
    $('rc-meta-link').textContent = staleDraft
      ? tr('Current draft needs an update', 'Нужно обновить черновик')
      : metaDraft ? destinationLabel(metaDraft) : '';
    const bot = saved.asset_type === 'bot' ? describeDestination(saved.bot_url) : null;
    $('rc-saved-goal').textContent = saved.asset_type
      ? [tr(assets[saved.asset_type], assetTranslations[saved.asset_type]),
         tr(goals[saved.asset_type][saved.event_type], goalTranslations[saved.event_type]),
         bot?.kind === 'bot' ? destinationLabel(bot) : null].filter(Boolean).join(' · ')
      : tr('Goal not selected', 'Цель не выбрана');
    const proof = $('rc-status');
    proof.replaceChildren();
    if (saved.asset_type) {
      const test = saved.verified_at
        ? tr('Last test ' + date(saved.verified_at), 'Последний тест ' + date(saved.verified_at))
        : tr('No test received for the current connection.', 'Тест по текущему подключению не получен.');
      const live = saved.last_live_at
        ? tr('Last live event ' + date(saved.last_live_at), 'Последнее рабочее событие ' + date(saved.last_live_at))
        : tr('No live server event received for the current connection.', 'По текущему подключению рабочих событий с сервера ещё нет.');
      for (const value of [test, live]) {
        const node = document.createElement('span');
        node.setAttribute('data-i18n-ignore', '');
        node.textContent = value;
        proof.append(node);
      }
    }
    const productMismatch = goalMismatch(product, null, saved);
    const mismatch = goalMismatch(product, metaDraft, saved) || productMismatch;
    $('project-route').hidden = false;
    $('project-path').hidden = !['bot','telegram','invite'].includes(product?.kind);
    $('project-safe-destination').textContent = destinationLabel(product);
    $('project-measurement').textContent = $('rc-saved-goal').textContent;
    $('project-measurement-status').textContent = Array.from(proof.children, node => node.textContent).join(' ');
    alert.hidden = !mismatch;
    if (mismatch) {
      const reason = productMismatch && saved.asset_type === 'website'
        ? tr('The product link opens Telegram.', 'Ссылка на продукт ведёт в Telegram.')
        : productMismatch || mismatch;
      overviewGoal($('rc-saved-goal').textContent + '. ' + reason, true);
      alert.querySelector('p').textContent = $('rc-saved-goal').textContent + '. ' + reason
        + tr(' This affects result tracking. Draft readiness is shown separately in the review queue.',
          ' Это влияет на учёт результатов. Готовность каждого текста показана в очереди согласования.');
    } else {
      const goal = $('rc-saved-goal').textContent;
      overviewGoal(saved.status === 'receiving'
        ? goal + tr(' · Source sending events', ' · Источник передаёт события') : goal, !saved.asset_type);
    }
    const notice = $('rc-mismatch');
    notice.hidden = !mismatch;
    notice.textContent = mismatch;
    $('rc-review-goal').hidden = !mismatch;
    warning.hidden = !mismatch;
    if (mismatch) warning.textContent = tr('Review destination and measurement goal', 'Сверьте назначение и цель измерения');
  }

  const current = revision => project?.project_id === getProject() && epoch === revision;
  const base = () => '/customer/workspace/' + encodeURIComponent(project.project_id) + '/results-connection';
  function clearKey() {
    $('rc-key-value').value = '';
    $('rc-secret').hidden = true;
    $('rc-replace').hidden = true;
  }
  function reset() {
    epoch++; connectorVersion++; project = null; saved = null; attempted = false; loading = false;
    card.open = false;
    card.setAttribute('aria-busy', 'false');
    $('rc-project').hidden = $('rc-form').hidden = $('rc-setup').hidden = $('rc-retry').hidden = true;
    presentScope();
    $('rc-form').reset();
    $('rc-server').open = $('rc-examples').open = false;
    $('rc-guide').textContent = '';
    $('rc-count').textContent = '';
    $('rc-test-link').removeAttribute('href'); $('rc-bot-test').hidden = true;
    $('rc-status').textContent = '';
    $('rc-connectors').replaceChildren();
    clearKey(); notice(''); summary('See what people do after they follow a campaign link.');
  }
  function setGoals(asset, selected) {
    const select = $('rc-goal');
    select.replaceChildren();
    for (const [value, label] of Object.entries(goals[asset] || {})) select.add(new Option(label, value));
    if (goals[asset]?.[selected]) select.value = selected;
    $('rc-bot-label').hidden = asset !== 'bot';
    $('rc-bot-url').required = asset === 'bot';
    $('rc-bot-url').disabled = asset !== 'bot';
    select.disabled = !asset;
  }
  function setBusy(busy) {
    loading = busy;
    card.setAttribute('aria-busy', String(busy));
    for (const id of ['rc-asset','rc-goal','rc-save','rc-key','rc-confirm-key','rc-check','rc-retry']) $(id).disabled = busy;
    $('rc-goal').disabled = busy || !$('rc-asset').value;
    $('rc-bot-url').disabled = busy || $('rc-asset').value !== 'bot';
  }
  function presentStatus() {
    const prefix = saved.asset_type ? assets[saved.asset_type] + ' · ' + goals[saved.asset_type][saved.event_type] : '';
    const states = {
      not_connected: 'Choose a destination to measure product results.',
      awaiting_test: 'Waiting for the first test or live event.',
      verified: 'Test received. Waiting for the first live event.',
      receiving: 'Receiving live results.',
    };
    const optionalSourceStates = {
      awaiting_test: 'View connected sources and server events.',
      verified: 'Server test received. Waiting for the first live server event.',
      receiving: 'Receiving live server events.',
    };
    const status = saved.asset_type && saved.asset_type !== 'bot'
      ? optionalSourceStates[saved.status] || states[saved.status] : states[saved.status];
    summary(prefix ? prefix + ' · ' + status : status);
    const count = $('rc-count'), liveCount = saved.live_count;
    count.hidden = !Number.isInteger(liveCount) || !['verified','receiving'].includes(saved.status) && !liveCount;
    const sourceNames = {TELEGRAM:'Telegram', INSTAGRAM:'Meta', REDDIT:'Reddit', TIKTOK:'TikTok'};
    const breakdown = Object.entries(saved.counts_by_source || {}).map(([source, n]) => (sourceNames[source] || source) + ' ' + n);
    count.textContent = count.hidden ? '' : 'Live server events since goal selection: ' + liveCount + (breakdown.length ? ' · ' + breakdown.join(', ') : '');
    presentScope();
  }

  function developerGuide(connection) {
    const {asset_type: asset, event_type: event} = connection;
    const test = new URL(connection.test_url, location.origin).href;
    const live = new URL(connection.live_url, location.origin).href;
    const intro = {
      website: 'On arrival, save the ptz_experiment query parameter with the visitor. When the selected action occurs, send it as experiment_id.',
      bot: 'When the bot receives /start with a Partizan placement tag, save the tag with the user. Send the exact tag as referral_token when the selected action occurs. Existing untagged traffic has no campaign attribution.',
      group: 'If you already record Telegram membership changes, associate a confirmed join with its Partizan placement. Send the placement’s referral_token when someone joins.',
      channel: 'If you already record Telegram subscriptions, associate a confirmed subscription with its Partizan placement. Send the placement’s referral_token when someone subscribes.',
    }[asset];
    const marker = asset === 'website' ? {experiment_id: '<UUID from ptz_experiment>'} : {referral_token: asset === 'bot' ? '<tag from /start>' : '<Partizan placement token>'};
    const example = {event_id:'<stable event UUID>',event_type:event,...marker,actor_id:'<pseudonymous customer ID>'};
    if (event === 'PAID') example.revenue = 9.99;
    const testPayload = {event_id:'<new test UUID>', event_type:event};
    if (asset === 'bot') testPayload.referral_token = '<actual test tag received by your bot>';
    const testStep = asset === 'bot'
      ? '1. If the stored /start tag begins with ptz_test_, route the selected event to the test URL below. Keep the actual tag from Telegram. Open the test link in Results, press Start, and perform the selected action. Test events stay outside campaign totals.'
      : '1. Send a test with a fresh UUID. Tests confirm delivery and do not enter campaign totals.';
    return {
      intro,
      text: [
        assets[asset] + ' · ' + goals[asset][event], intro,
        'Send requests from your server or a private HTTP step in your bot builder. Store the event key as a secret. Use Content-Type: application/json and the X-Partizan-Event-Key header.',
        testStep,
        'POST ' + test, JSON.stringify(testPayload, null, 2),
        '2. Send one live event when the action occurs. Keep its event_id for retries and use the same pseudonymous actor_id for that customer. Omit chat text and contact details.',
        'POST ' + live, JSON.stringify(example, null, 2),
        '3. Open Results → Connect results → Refresh connection status to confirm delivery.',
      ].join('\n\n'),
    };
  }
  function installConnectors() {
    const revision = epoch, version = ++connectorVersion;
    if (!saved?.asset_type || !card.open || !visible()) return;
    const ownerBase = base();
    const isCurrent = () => current(revision) && version === connectorVersion && card.open && visible() && !$('rc-setup').hidden;
    window.PartizanResultConnectors?.mount($('rc-connectors'), {
      asset: saved.asset_type, productId: saved.product_id, productUrl: projectUrl(project),
      request: (suffix, method, body) => {
        if (!isCurrent()) return Promise.reject(new Error('Reopen this project to continue.'));
        return request(ownerBase + suffix, method, body);
      },
      isCurrent,
      updateStatus: message => {
        if (!isCurrent()) return;
        if (message) summary(assets[saved.asset_type] + ' · ' + goals[saved.asset_type][saved.event_type] + ' · ' + message);
        else presentStatus();
      },
    });
  }
  function render(connection) {
    if (!['not_connected','awaiting_test','verified','receiving'].includes(connection?.status) ||
        (connection.asset_type && !goals[connection.asset_type]?.[connection.event_type])) {
      throw new Error('Partizan returned an incomplete connection status.');
    }
    const before = saved;
    saved = connection;
    $('rc-form').hidden = !connection.product_id;
    $('rc-project').hidden = Boolean(connection.product_id);
    $('rc-retry').hidden = true;
    if (!connection.product_id) {
      $('rc-setup').hidden = true;
      presentScope();
      summary('Complete your product brief to connect results.');
      return;
    }
    const productBot = connection.product_destination?.kind === 'bot' ? connection.product_destination : null;
    const asset = connection.asset_type || (productBot ? 'bot' : defaultAsset(project));
    $('rc-asset').value = asset;
    setGoals(asset, connection.event_type);
    const url = projectUrl(project);
    let botDefault = '';
    try {
      const address = new URL(url);
      if (['t.me','telegram.me'].includes(address.hostname) && /^\/[\w]+bot\/?$/i.test(address.pathname)) botDefault = 'https://t.me' + address.pathname;
    } catch { /* Blank or non-URL product brief. */ }
    $('rc-bot-url').value = connection.bot_url || (productBot ? 'https://' + productBot.address : botDefault);
    $('rc-key').textContent = connection.key_configured ? 'Replace event key' : 'Create event key';
    $('rc-setup').hidden = !connection.asset_type;
    $('rc-test-link').removeAttribute('href');
    $('rc-bot-test').hidden = true;
    if (connection.asset_type === 'bot' && connection.bot_test_link) {
      const target = new URL(connection.bot_test_link, location.origin);
      if (target.origin === 'https://t.me' && !target.username && !target.password) {
        $('rc-test-link').href = target.href;
        $('rc-bot-test').hidden = false;
      }
    }
    if (connection.asset_type) {
      const guide = developerGuide(connection);
      $('rc-guide').textContent = guide.text;
      $('rc-instructions').textContent = guide.intro;
      if (!before || before.asset_type !== connection.asset_type) $('rc-server').open = connection.asset_type === 'bot';
    }
    presentStatus();
    installConnectors();
  }
  async function request(url, method = 'GET', body) {
    const controller = new AbortController();
    const reporting = (method === 'PUT' && url.endsWith('/analytics')) || (method === 'POST' && url.endsWith('/analytics/refresh'));
    const timer = setTimeout(() => controller.abort(), reporting ? 45000 : 15000);
    try {
      const response = await fetch(url, {
        method, credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        ...(body !== undefined ? {headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {}),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        const error = new Error(typeof payload.detail === 'string' ? payload.detail : 'Check the values and try again.');
        error.status = response.status;
        throw error;
      }
      return payload;
    } finally { clearTimeout(timer); }
  }
  async function run(task) {
    if (!project || loading || project.project_id !== getProject()) return;
    const revision = epoch;
    setBusy(true); notice('');
    try {
      await task(() => current(revision));
    } catch (error) {
      if (!current(revision)) return;
      if ([401,403].includes(error.status)) {
        reset();
        summary('Sign in to this project to view its connection.');
        return;
      }
      notice(error.name === 'AbortError' ? 'The request timed out. Refresh the connection status to check the result.' : error.message);
      if (!saved) {
        $('rc-retry').hidden = false;
        summary('Connection status could not be read.');
        presentScope();
      }
    } finally { if (current(revision)) setBusy(false); }
  }
  const load = () => {
    if (!project || loading) return;
    attempted = true;
    return run(async active => {
      const connection = await request(base());
      if (active()) render(connection);
    });
  };
  function updateVisibility() {
    if (!project || !visible()) {
      if (card.open) card.open = false;
      clearKey();
      return;
    }
    if (!attempted) load();
  }
  const receive = event => {
    const {projectId, data} = event.detail || {};
    if (!projectId || projectId !== getProject() || data?.project?.project_id !== projectId) return;
    const changed = project?.project_id !== projectId || project?.product_id !== data.project.product_id;
    if (changed) reset();
    project = data.project;
    presentScope();
    // The same read supplies Overview, Review and Product. Connector setup stays lazy.
    if (changed && data.performance?.periods?.['7']?.acquisition) load();
    if (changed && location.hash.split('?')[0] === '#/results/connect') {
      window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section:'results'}}));
      card.open = true;
    }
    updateVisibility();
  };
  card.addEventListener('toggle', () => {
    if (card.open) {
      if (saved) installConnectors();
      else if (!loading) load();
      // Opening from Overview or a deep link can put the form below the chart.
      if (visible()) card.scrollIntoView?.({block:'start', behavior:'instant'});
    } else {
      connectorVersion++;
      $('rc-connectors').replaceChildren();
      clearKey();
    }
  });
  $('rc-server').addEventListener('toggle', () => { if (!$('rc-server').open) clearKey(); });
  const showSavedSetup = () => {
    if (!saved?.asset_type) return;
    const asset = $('rc-asset').value;
    const matches = saved.asset_type === asset && saved.event_type === $('rc-goal').value
      && (asset !== 'bot' || (saved.bot_url || '') === $('rc-bot-url').value.trim());
    if (matches === !$('rc-setup').hidden) return;
    $('rc-setup').hidden = !matches;
    if (matches) { notice(''); installConnectors(); }
    else {
      connectorVersion++;
      clearKey();
      notice('Save this goal to see its connection instructions.');
    }
  };
  $('rc-asset').addEventListener('change', () => { setGoals($('rc-asset').value); showSavedSetup(); });
  $('rc-goal').addEventListener('change', showSavedSetup);
  $('rc-bot-url').addEventListener('input', showSavedSetup);
  $('rc-form').addEventListener('submit', event => {
    event.preventDefault();
    const asset = $('rc-asset').value, goal = $('rc-goal').value;
    if (!goals[asset]?.[goal]) return;
    run(async active => {
      const payload = {asset_type:asset, event_type:goal};
      if (asset === 'bot') payload.bot_url = $('rc-bot-url').value.trim();
      const connection = await request(base(), 'PUT', payload);
      if (!active()) return;
      clearKey(); render(connection); notice('Goal saved.');
    });
  });
  async function issueKey(replace) {
    return run(async active => {
      const result = await request(base() + '/key', 'POST', {replace});
      if (!active()) return;
      if (!result.event_key) throw new Error('The key could not be shown. Refresh the status before trying again.');
      saved = {...saved, key_configured:true, key_hint:result.key_hint, status:'awaiting_test', last_live_at:null, verified_at:null};
      presentStatus();
      $('rc-key').textContent = 'Replace event key';
      $('rc-replace').hidden = true;
      if (card.open && $('rc-server').open && visible()) {
        $('rc-key-value').value = result.event_key;
        $('rc-secret').hidden = false;
        $('rc-key-value').focus(); $('rc-key-value').select();
      }
    });
  }
  $('rc-key').addEventListener('click', () => {
    if (!saved) return;
    if (saved.key_configured) { clearKey(); $('rc-replace').hidden = false; $('rc-cancel-key').focus(); }
    else issueKey(false);
  });
  $('rc-confirm-key').addEventListener('click', () => issueKey(true));
  $('rc-cancel-key').addEventListener('click', clearKey);
  $('rc-hide-key').addEventListener('click', clearKey);
  $('rc-copy').addEventListener('click', async () => {
    const revision = epoch, instructions = $('rc-guide').textContent;
    try {
      await navigator.clipboard.writeText(instructions);
      if (current(revision)) notice('Developer instructions copied.');
    } catch {
      if (!current(revision)) return;
      $('rc-examples').open = true;
      const range = document.createRange();
      range.selectNodeContents($('rc-guide'));
      const selection = window.getSelection();
      selection.removeAllRanges(); selection.addRange(range);
      notice('Instructions selected. Copy them to share with your developer.');
    }
  });
  $('rc-review-goal').addEventListener('click', () => $('rc-asset').focus());
  $('rc-open-meta').addEventListener('click', () => {
    if (saved?.meta_draft_requires_review && project?.project_id === getProject()) {
      window.dispatchEvent(new CustomEvent('partizan:manage-channel', {detail:{platform:'INSTAGRAM'}}));
    }
  });

  window.addEventListener('partizan:languagechange', presentScope);
  window.addEventListener('partizan:telegram-bot-updated', event => {
    const id = event.detail?.projectId;
    if (!id || id !== getProject() || id !== project?.project_id) return;
    // Invalidate stale destination reads without editing the separate tracking goal.
    const previous = project;
    reset();
    project = previous;
    load();
  });
  $('rc-check').addEventListener('click', load);
  $('rc-retry').addEventListener('click', load);
  $('project-switcher')?.addEventListener('change', reset, true);
  window.addEventListener('partizan:workspace-loading', event => {
    if (!event.detail?.refreshing || event.detail?.projectId !== project?.project_id) reset();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.accessLost && event.detail?.projectId === project?.project_id) reset();
  });
  for (const name of ['partizan:workspace-ready','partizan:workspace-snapshot']) window.addEventListener(name, receive);
  const observer = new MutationObserver(updateVisibility);
  for (const node of [workspace, activity]) observer.observe(node, {attributes:true, attributeFilter:['class']});
  observer.observe(root, {attributes:true, attributeFilter:['data-design-hidden']});
  reset();
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
})();
