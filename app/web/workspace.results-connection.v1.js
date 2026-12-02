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
  const getProject = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  const workspace = $('workspace'), root = $('results-performance'), activity = root.closest('[data-tab-panel]');
  const visible = () => !workspace.classList.contains('hidden') && !activity.classList.contains('hidden') && !root.hasAttribute('data-design-hidden');
  const summary = message => { $('rc-summary').textContent = message; };
  const notice = message => { $('rc-notice').textContent = message; };
  const date = value => {
    const timestamp = new Date(value);
    return value && Number.isFinite(timestamp.getTime())
      ? timestamp.toLocaleString('en-GB', {dateStyle:'medium', timeStyle:'short', timeZone:'UTC'}) + ' UTC' : '';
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
    const proof = [];
    if (saved.verified_at) proof.push('Last test ' + date(saved.verified_at));
    if (saved.last_live_at) proof.push('Last live event ' + date(saved.last_live_at));
    const count = $('rc-count'), liveCount = saved.live_count;
    count.hidden = !Number.isInteger(liveCount) || !['verified','receiving'].includes(saved.status) && !liveCount;
    const sourceNames = {TELEGRAM:'Telegram', INSTAGRAM:'Meta', REDDIT:'Reddit', TIKTOK:'TikTok'};
    const breakdown = Object.entries(saved.counts_by_source || {}).map(([source, n]) => (sourceNames[source] || source) + ' ' + n);
    count.textContent = count.hidden ? '' : 'Live server events since goal selection: ' + liveCount + (breakdown.length ? ' · ' + breakdown.join(', ') : '');
    $('rc-status').textContent = proof.join(' · ') || (saved.asset_type ? 'No confirmed server events yet.' : '');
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
      summary('Complete your product brief to connect results.');
      return;
    }
    const asset = connection.asset_type || defaultAsset(project);
    $('rc-asset').value = asset;
    setGoals(asset, connection.event_type);
    const url = projectUrl(project);
    let botDefault = '';
    try {
      const address = new URL(url);
      if (['t.me','telegram.me'].includes(address.hostname) && /^\/[\w]+bot\/?$/i.test(address.pathname)) botDefault = 'https://t.me' + address.pathname;
    } catch { /* Blank or non-URL product brief. */ }
    $('rc-bot-url').value = connection.bot_url || botDefault;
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
      if (!saved) { $('rc-retry').hidden = false; summary('Connection status could not be read.'); }
    } finally { if (current(revision)) setBusy(false); }
  }
  const load = () => {
    if (!project || loading || !visible()) return;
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
