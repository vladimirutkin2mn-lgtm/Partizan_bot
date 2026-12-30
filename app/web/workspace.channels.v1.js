(() => {
  const $ = (id) => document.getElementById(id);
  const snapshot = $('channel-snapshot');
  const tableBody = $('channels-table-body');
  const workspace = $('workspace');
  if (!snapshot || !tableBody || !workspace) return;

  const MODE_LABELS = {
    MANUAL: "I'll do it myself",
    CLIENT_OWNED: 'Use my account',
    PARTIZAN_MANAGED: 'Let Partizan handle it',
  };
  const CAPABILITY_LABELS = {
    SEARCH: 'Research',
    DRAFT: 'Draft',
    PUBLISH: 'Publish',
    MEASURE: 'Measure',
  };

  let renderTimer = null;
  let awaitingProjectSnapshot = false;
  let syncing = false;
  let latestChannels = [];
  let communityActions = [];
  let communityReadState = null, channelLaunchSnapshot = null;
  let communityActionsProjectId = null, communityReadGeneration = 0;
  let reviewReadTimer = null, lastReviewRead = 0, lastSearchSignal = '', communityAsOf = null;
  let selectedCommunityAction = null;
  let communityPublishInFlight = false;
  let communityReviewOpener = null;
  let focusedPlatform = null;
  let telegramChallenge = null;
  let telegramAutomation = null;
  let channelReadProject = null;
  let channelReadGeneration = 0;
  let channelDetailsReadFailed = false;
  let workspaceData = null;
  let seededWorkspace = null;
  let telegramModeDraft = null;
  let telegramModeBase = null;
  let telegramModeSaving = false;
  let telegramModeMessage = '';
  let connectionReadErrors = new Set();
  let automationReadFailed = false;
  let projectEpoch = 0;
  let overviewSignature = null;
  const connectionState = new Map();

  const escapeHtml = (value) => String(value ?? '').replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
  }[char]));
  const tr = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
  const money = (value) => `$${Number(value || 0).toLocaleString('en-US', { maximumFractionDigits: 2 })}`;
  const roas = (value) => value == null ? '—' : `${Number(value).toFixed(2)}×`;
  const currentProjectId = () => new URLSearchParams(window.location.search).get('project');
  const channelEnabled = (channel) => channel.mode !== 'OFF';
  const partizanMeta = channel => channel.platform === 'INSTAGRAM' && (
    channel.meta_account_mode === 'PARTIZAN_MANAGED' ||
    (!channel.meta_account_mode && !channel.connected && channel.publisher_mode !== 'CLIENT_OWNED')
  );
  const previewLink = (channel, feedback = false) => {
    if (channel.platform !== 'INSTAGRAM' || (!channel.meta_ad_preview_available && !channel.meta_ad_preview_enabled)) return '';
    if (feedback && !channel.meta_ad_preview_available) return '';
    const action = channel.meta_ad_preview_available ? 'view' : 'prepare';
    const label = feedback ? tr('Give feedback', 'Оставить отзыв') : channel.meta_ad_preview_available
      ? tr('View ad', 'Посмотреть объявление') : tr('Prepare ad preview', 'Подготовить объявление');
    return `<button type="button" class="ws-text-link meta-preview-link" data-meta-ad-preview="${action}" data-preview-project="${escapeHtml(currentProjectId())}"${feedback ? ' data-preview-feedback' : ''}>${label}</button>`;
  };
  const capability = (channel, name) => (channel.capabilities || []).find((item) => item.capability === name) || null;
  const publisherMode = (channel, name) => (channel.publisher_modes || []).find((item) => item.mode === name) || null;
  const clientOwnedMode = (channel) => publisherMode(channel, 'CLIENT_OWNED');
  const managedMode = (channel) => publisherMode(channel, 'PARTIZAN_MANAGED');
  const canPublish = (channel) => Boolean(capability(channel, 'PUBLISH')?.ready);
  const enabledMode = (channel) => channel.publisher_mode !== 'MANUAL' && canPublish(channel) ? 'AUTO' : 'RESEARCH_ONLY';

  const api = async (path, options = {}, onRead = null) => {
    const requestProject = currentProjectId(), epoch = projectEpoch;
    const response = await fetch(path, {
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    if (epoch !== projectEpoch || requestProject !== currentProjectId()) throw new Error('Project changed. Reopen the channel to continue.');
    if (!response.ok) {
      let message = `Request failed (${response.status})`;
      try {
        const payload = await response.json();
        message = payload.detail || payload.message || message;
      } catch (_) {
        // Keep the HTTP fallback.
      }
      throw Object.assign(new Error(message), {status:response.status});
    }
    if (response.status === 204) return null;
    const payload = await response.json();
    if (epoch !== projectEpoch || requestProject !== currentProjectId()) throw new Error('Project changed. Reopen the channel to continue.');
    onRead?.(response);
    return payload;
  };

  const showNotice = (message, isError = false) => {
    const notice = $('notice');
    if (!notice) return;
    notice.textContent = message;
    notice.classList.remove('hidden', 'error');
    if (isError) notice.classList.add('error');
    window.setTimeout(() => notice.classList.add('hidden'), 4400);
  };

  const notifyCommunityActionUpdated = (projectId, actionId, operation) => {
    window.dispatchEvent(new CustomEvent('partizan:community-action-updated', {
      detail: { projectId, actionId, operation },
    }));
  };

  const ensureStyles = () => {
    if ($('community-channel-styles')) return;
    const style = document.createElement('style');
    style.id = 'community-channel-styles';
    style.textContent = `
      .channels-summary{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0 14px}.channels-summary span{padding:7px 9px;border:1px solid var(--line);border-radius:999px;color:var(--muted);font-size:10px}.channels-summary b{color:var(--soft)}
      .channel-toggle-control{display:inline-flex;align-items:center;gap:7px;font-size:10px;color:var(--soft);cursor:pointer}.channel-toggle-control input{position:absolute;opacity:0;pointer-events:none}.channel-toggle-track{width:32px;height:18px;border-radius:999px;background:rgba(255,255,255,.11);border:1px solid var(--line-strong);position:relative}.channel-toggle-track:after{content:"";position:absolute;width:12px;height:12px;border-radius:50%;background:var(--muted);top:2px;left:2px;transition:.16s}.channel-toggle:checked+.channel-toggle-track{background:rgba(201,255,101,.14);border-color:rgba(201,255,101,.3)}.channel-toggle:checked+.channel-toggle-track:after{left:16px;background:var(--accent)}
      .channel-detail-status{display:inline-flex;padding:5px 8px;border-radius:999px;border:1px solid var(--line-strong);font-size:9px;color:var(--muted);white-space:nowrap}.channel-detail-status.connected,.channel-detail-status.enabled{color:var(--accent);border-color:rgba(201,255,101,.3);background:rgba(201,255,101,.05)}.channel-detail-status.needs{color:var(--warn);border-color:rgba(255,212,121,.27)}.channel-detail-status.off{opacity:.7}
      .channel-execution-row td{padding:0!important;background:rgba(255,255,255,.012)}.channel-execution-panel{padding:14px 16px 16px;display:grid;grid-template-columns:minmax(220px,.8fr) minmax(280px,1.2fr);gap:14px;border-bottom:1px solid var(--line)}.channel-execution-panel.is-focused{outline:1px solid rgba(201,255,101,.34);outline-offset:-1px;background:rgba(201,255,101,.025)}.channel-execution-panel h4{font-size:11px;margin:0 0 8px}.channel-execution-panel p{font-size:10px;line-height:1.5;color:var(--muted);margin:6px 0}.channel-mode-box,.channel-connection-box{padding:12px;border:1px solid var(--line);border-radius:13px;background:rgba(255,255,255,.018)}
      .channel-publisher-select{width:100%;height:38px;border:1px solid var(--line-strong);border-radius:10px;background:#11141b;color:var(--text);padding:0 9px;font:inherit;font-size:11px}.channel-mode-blocker{min-height:15px}.channel-capabilities{display:flex;flex-wrap:wrap;gap:6px;margin-top:9px}.channel-capability{padding:4px 7px;border:1px solid var(--line);border-radius:999px;font-size:9px;color:var(--muted)}.channel-capability.ready{color:var(--accent);border-color:rgba(201,255,101,.24)}
      .channel-connection-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}.channel-connection-head strong,.channel-connection-head small{display:block}.channel-connection-head small{font-size:9px;color:var(--muted);margin-top:4px}.channel-inline-form{display:grid;grid-template-columns:1fr auto;gap:8px;margin-top:10px}.channel-inline-form.telegram-confirm{grid-template-columns:1fr 1fr auto}.channel-inline-form input{min-width:0;height:38px;border:1px solid var(--line-strong);border-radius:10px;background:#11141b;color:var(--text);padding:0 10px;font:inherit;font-size:11px}.channel-inline-form .button,.channel-connection-box>.button{padding:9px 12px;font-size:11px}.channel-connection-actions{display:flex;gap:7px;align-items:center;flex-wrap:wrap;margin-top:9px}.channel-safe-note{font-size:9px!important;color:var(--muted);margin-top:9px!important}.channel-connect-button{border:1px solid var(--line-strong);border-radius:9px;background:rgba(255,255,255,.04);color:var(--soft);font:inherit;font-size:10px;padding:7px 9px;cursor:pointer}.channel-connect-button:disabled{opacity:.5;cursor:not-allowed}.telegram-automation-panel{margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}.telegram-automation-panel header{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}.telegram-automation-panel header strong,.telegram-automation-panel header small{display:block}.telegram-automation-panel header small{font-size:9px;color:var(--muted);margin-top:4px}.telegram-automation-form{margin-top:10px;display:grid;gap:9px}.telegram-automation-limit{display:grid;grid-template-columns:minmax(0,1fr) 90px;gap:8px;align-items:center;font-size:10px;color:var(--soft)}.telegram-automation-limit input{width:100%;height:36px;border:1px solid var(--line-strong);border-radius:9px;background:#11141b;color:var(--text);padding:0 9px;font:inherit}.telegram-automation-confirm{display:flex;gap:8px;align-items:flex-start;font-size:9px;line-height:1.45;color:var(--muted)}.telegram-automation-confirm input{margin-top:2px}.telegram-automation-blockers{font-size:9px;color:var(--warn);line-height:1.45;margin-top:8px}
      .community-action-inbox{margin:0 0 16px;padding:14px;border:1px solid var(--line);border-radius:14px;background:rgba(255,255,255,.018)}.community-action-inbox>header{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;margin-bottom:10px}.community-action-inbox h4{margin:0;font-size:12px}.community-action-inbox header p{margin:4px 0 0;font-size:10px;color:var(--muted)}.community-action-list{display:grid;gap:8px}.community-action-card{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;padding:11px;border:1px solid var(--line);border-radius:11px}.community-action-card strong,.community-action-card small{display:block}.community-action-card small{margin-top:4px;color:var(--muted);font-size:9px;line-height:1.45}.community-action-meta{display:flex;gap:6px;flex-wrap:wrap;margin-top:7px}.community-action-meta span{font-size:9px;padding:3px 6px;border:1px solid var(--line);border-radius:999px;color:var(--muted)}.community-action-actions{display:flex;align-items:center;gap:6px;flex-wrap:wrap}.community-action-actions .button{padding:7px 9px;font-size:10px}.community-action-empty{font-size:10px;color:var(--muted)}
      .community-action-modal{position:fixed;inset:0;z-index:1000;display:flex;align-items:center;justify-content:center;padding:20px;background:rgba(4,6,10,.78);backdrop-filter:blur(8px)}.community-action-modal.hidden{display:none}.community-action-dialog{width:min(640px,100%);max-height:min(760px,90vh);overflow:auto;border:1px solid var(--line-strong);border-radius:16px;background:#11141b;padding:18px;box-shadow:0 22px 80px rgba(0,0,0,.45)}.community-action-dialog header{display:flex;justify-content:space-between;gap:12px}.community-action-dialog h3{margin:0;font-size:16px}.community-action-dialog p{font-size:10px;line-height:1.55;color:var(--muted)}.community-action-review{display:grid;gap:10px;margin:14px 0}.community-action-review div{padding:10px;border:1px solid var(--line);border-radius:10px}.community-action-review span{display:block;font-size:9px;color:var(--muted);margin-bottom:5px}.community-action-review code,.community-action-review pre{white-space:pre-wrap;word-break:break-word;font:inherit;font-size:10px;color:var(--soft);margin:0}.community-action-confirm{display:flex;gap:8px;align-items:flex-start;font-size:10px;line-height:1.45;color:var(--soft)}.community-action-modal-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:14px}.community-action-modal-actions .button{font-size:10px;padding:8px 11px}
      @media(max-width:760px){.channel-execution-panel{grid-template-columns:1fr}.channel-inline-form,.channel-inline-form.telegram-confirm{grid-template-columns:1fr}.channel-inline-form .button{width:100%}.community-action-card{grid-template-columns:1fr}.community-action-actions{justify-content:flex-start}}
    `;
    style.textContent += '\n.community-action-dialog [hidden]{display:none!important}';
    style.textContent += '\n#community-action-edit{display:block;box-sizing:border-box;width:100%;min-width:0;font-size:16px;line-height:1.5;overflow-wrap:anywhere}#community-action-review{grid-template-columns:minmax(0,1fr)}';
    style.textContent += '\n.community-action-copy{white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px;line-height:1.5}.community-action-dialog h3{font-size:18px}.community-action-review code,.community-action-review pre{font-size:14px;line-height:1.5}.community-action-review span{font-size:12px}.community-action-dialog p,.community-action-confirm{font-size:14px;line-height:1.5}.community-action-modal-actions{flex-wrap:wrap}.community-action-modal-actions .button{font-size:13px}';
    document.head.append(style);
  };

  const publisherModeLabel = (mode) => ({
    MANUAL: tr(MODE_LABELS.MANUAL, 'Я сделаю сам'),
    CLIENT_OWNED: tr(MODE_LABELS.CLIENT_OWNED, 'Использовать мой аккаунт'),
    PARTIZAN_MANAGED: tr(MODE_LABELS.PARTIZAN_MANAGED, 'Доверить Partizan'),
  })[mode] || mode || tr('Manual', 'Вручную');

  const connectionFor = (platform) => connectionState.get(platform) || null;
  const connectionActive = (platform) => connectionFor(platform)?.status === 'ACTIVE';

  const detailStatus = (channel) => {
    if (!channelEnabled(channel)) return ['Off', 'off'];
    if (partizanMeta(channel) && channel.mode !== 'AUTO') return channel.meta_ad_preview_enabled
      ? ['Ad preparation on', 'enabled'] : ['Off', 'off'];
    if (channel.publisher_mode === 'PARTIZAN_MANAGED') {
      return managedMode(channel)?.available ? ['Partizan managed', 'connected'] : ['Managed unavailable', 'needs'];
    }
    if (channel.publisher_mode === 'CLIENT_OWNED') {
      if (channel.connected === false || connectionFor(channel.platform)?.status === 'DISCONNECTED') return ['Needs connection', 'needs'];
      if (canPublish(channel)) return ['Client account ready', 'connected'];
      return ['Connected · gated', 'needs'];
    }
    return canPublish(channel) ? ['Manual · publish capable', 'enabled'] : ['Research + manual', 'enabled'];
  };

  const channelSubline = (channel) => {
    if (!channelEnabled(channel)) return 'Off · history stays visible';
    if (partizanMeta(channel) && channel.mode !== 'AUTO') {
      return channel.meta_ad_preview_enabled ? 'Ad preparation on' : 'Prepare an ad for Facebook or Instagram';
    }
    if (channel.execution_blocker && channel.publisher_mode !== 'MANUAL') return channel.execution_blocker;
    if (channel.publisher_mode === 'PARTIZAN_MANAGED') {
      return managedMode(channel)?.available ? 'Partizan can fulfill an eligible approved action' : (managedMode(channel)?.blocker || 'Managed execution is not available');
    }
    if (channel.publisher_mode === 'CLIENT_OWNED') {
      const connected = connectionActive(channel.platform) || channel.connected === true;
      if (!connected) return `${publisherModeLabel(channel.publisher_mode)} · connection required`;
      return canPublish(channel) ? `${publisherModeLabel(channel.publisher_mode)} · execution ready` : (capability(channel, 'PUBLISH')?.blocker || 'Connected · publish gate not ready');
    }
    return 'Research here · execute manually when you choose';
  };

  const setupNeeded = (channel) => channel.publisher_mode === 'CLIENT_OWNED'
    && ['TELEGRAM', 'REDDIT'].includes(channel.platform)
    && !(connectionActive(channel.platform) || channel.connected === true);

  const overviewControl = (channel, inSettings = false) => {
    if (partizanMeta(channel) && channel.mode !== 'AUTO') {
      const on = channel.meta_ad_preview_enabled === true;
      return `<label class="channel-toggle-control"><input class="channel-toggle" type="checkbox" data-platform="INSTAGRAM" data-on-mode="RESEARCH_ONLY" aria-label="${tr('Prepare Meta ads', 'Подготовка рекламы в Meta')}"${on ? ' checked' : ''}><span class="channel-toggle-track" aria-hidden="true"></span><span class="channel-toggle-label">${on ? tr('On', 'Вкл.') : tr('Off', 'Выкл.')}</span></label>`;
    }
    const v3 = Boolean(workspaceData?.data?.performance?.periods?.['7']?.acquisition);
    if (v3) {
      const on = channel.mode === 'AUTO';
      if (!on && (channel.publisher_mode === 'MANUAL' || !canPublish(channel)
          || setupNeeded(channel) || connectionReadErrors.has(channel.platform))) {
        return inSettings ? '' : `<button class="channel-connect-button" type="button" data-focus-channel="${escapeHtml(channel.platform)}" data-i18n="Настроить продвижение">Set up promotion</button>`;
      }
      return `<label class="channel-toggle-control"><input class="channel-toggle" type="checkbox" data-platform="${escapeHtml(channel.platform)}" data-on-mode="AUTO" aria-label="${escapeHtml(tr(`${channel.label} promotion enabled`, `Продвижение в ${channel.label}`))}"${on ? ' checked' : ''}><span class="channel-toggle-track" aria-hidden="true"></span><span class="channel-toggle-label">${on ? tr('On', 'Вкл.') : tr('Off', 'Выкл.')}</span></label>`;
    }
    if (setupNeeded(channel) && clientOwnedMode(channel)?.available) {
      return `<button class="channel-connect-button" type="button" data-focus-channel="${escapeHtml(channel.platform)}">Set up</button>`;
    }
    if (channel.platform === 'INSTAGRAM' && channel.publisher_mode === 'CLIENT_OWNED' && !channel.connected) {
      if (inSettings) return '';
      if (!channel.autonomous_execution_available) return '<span class="channel-detail-status needs">Unavailable</span>';
      return '<button class="channel-connect-button" type="button" data-channel-connect="INSTAGRAM">Connect</button>';
    }
    const checked = channelEnabled(channel) ? ' checked' : '';
    const label = channelEnabled(channel) ? tr('On', 'Вкл.') : tr('Off', 'Выкл.');
    return `<label class="channel-toggle-control"><input class="channel-toggle" type="checkbox" data-platform="${escapeHtml(channel.platform)}" data-on-mode="${escapeHtml(enabledMode(channel))}" aria-label="${escapeHtml(tr(`${channel.label} enabled`, `Канал ${channel.label} включён`))}"${checked}><span class="channel-toggle-track" aria-hidden="true"></span><span class="channel-toggle-label">${label}</span></label>`;
  };

  const syncMetaSettingsControl = (channels) => {
    const meta = channels.find((channel) => channel.platform === 'INSTAGRAM');
    const button = $('meta-connect');
    const detail = $('meta-detail');
    if (!meta || !button) return;
    if (meta.meta_account_mode === 'PARTIZAN_MANAGED') {
      button.dataset.partizanMetaManaged = 'true';
      delete button.dataset.partizanMetaUnavailable;
      button.disabled = true;
      button.textContent = 'Managed by Partizan';
      if (detail) detail.textContent = meta.execution_blocker || 'Partizan manages the advertising account and payment setup.';
      return;
    }
    if (button.dataset.partizanMetaManaged === 'true') {
      delete button.dataset.partizanMetaManaged;
      button.disabled = false;
      button.textContent = meta.connected ? 'Reconnect Meta →' : 'Connect Meta →';
    }
    if (meta.connected) return;
    if (!meta.autonomous_execution_available) {
      button.dataset.partizanMetaUnavailable = 'true';
      button.disabled = true;
      button.textContent = 'Meta activation pending';
      if (detail) detail.textContent = meta.execution_blocker || 'Meta customer connection is temporarily unavailable';
      return;
    }
    if (button.dataset.partizanMetaUnavailable === 'true') {
      delete button.dataset.partizanMetaUnavailable;
      button.disabled = false;
      button.textContent = 'Connect Meta →';
      if (detail) detail.textContent = 'No account access yet.';
    }
  };

  const modeOptions = (channel) => {
    const returned = channel.publisher_modes || [];
    const modes = returned.length ? returned : [{ mode: channel.publisher_mode || 'MANUAL', available: true, blocker: null }];
    return modes.map((item) => {
      const selected = item.mode === channel.publisher_mode ? ' selected' : '';
      const disabled = item.available ? '' : ' disabled';
      const suffix = item.available ? '' : tr(' — unavailable', ' — недоступно');
      return `<option value="${escapeHtml(item.mode)}"${selected}${disabled}>${escapeHtml(publisherModeLabel(item.mode) + suffix)}</option>`;
    }).join('');
  };

  const modeBlocker = (channel) => {
    if (channel.meta_account_mode === 'PARTIZAN_MANAGED') {
      return channel.execution_blocker || 'Partizan manages the advertising account.';
    }
    const selected = publisherMode(channel, channel.publisher_mode);
    if (selected && !selected.available) return selected.blocker || 'This execution mode is not available.';
    if (channel.publisher_mode !== 'MANUAL' && channel.execution_blocker) return channel.execution_blocker;
    return channel.publisher_mode === 'MANUAL'
      ? 'No account connection is required. Partizan will not publish on your behalf in this mode.'
      : 'Mode availability comes from the live backend capability and policy gates.';
  };

  const capabilitiesHtml = (channel) => (channel.capabilities || []).map((item) => {
    const ready = item.ready ? ' ready' : '';
    const title = item.blocker ? ` title="${escapeHtml(item.blocker)}"` : '';
    const localized = { SEARCH: 'Поиск', DRAFT: 'Черновики', PUBLISH: 'Публикации', MEASURE: 'Измерение' };
    const label = CAPABILITY_LABELS[item.capability] || item.capability;
    return `<span class="channel-capability${ready}"${title}>${escapeHtml(tr(label, localized[item.capability] || label))} ${item.ready ? '✓' : '·'}</span>`;
  }).join('');

  const telegramNeedsReview = () => telegramAutomation?.review_policy !== 'AUTOMATIC';
  const telegramReviewCopy = () => telegramNeedsReview()
    ? 'Manual approval required. Partizan can prepare drafts; each comment needs your review and exact-text confirmation before sending. Enabling or resuming this permission keeps manual approval required.'
    : 'Automatic publishing is enabled by the saved review policy. Eligible messages may be approved and sent without per-comment confirmation within the saved limits.';

  const telegramAutomationHtml = () => {
    if (automationReadFailed) return '<p class="channel-manage-error">Publishing permission could not be read. Reopen Telegram to retry.</p>';
    const automation = telegramAutomation || {};
    const status = automation.status || 'DISABLED';
    const cap = Number(automation.max_publishes_per_day || 1);
    const blockers = Array.isArray(automation.blockers) ? automation.blockers.filter(Boolean) : [];
    const statusClass = status === 'ENABLED' ? 'connected' : (status === 'DISABLED' ? 'off' : 'needs');
    const automaticChannelOn = latestChannels.find((item) => item.platform === 'TELEGRAM')?.mode === 'AUTO';
    const statusLabel = {
      DISABLED: 'Disabled',
      ENABLED: automaticChannelOn ? (telegramNeedsReview() ? 'Permission saved · manual approval' : 'Permission enabled') : 'Channel off · permission saved',
      PAUSED: 'Paused',
      REVOKED: 'Revoked',
    }[status] || status;
    const blockersHtml = blockers.length
      ? `<div class="telegram-automation-blockers">${escapeHtml(blockers.join(' · '))}</div>`
      : '';
    const buttonLabel = status === 'ENABLED' ? 'Save permission settings' : status === 'PAUSED' ? 'Resume automation' : (status === 'REVOKED' ? 'Re-enable automation' : 'Enable automation');
    const disabled = automation.readiness_ok === false ? ' disabled' : '';
    const form = `<form class="telegram-automation-form" data-telegram-automation-enable><label class="telegram-automation-limit"><span>Maximum confirmed publishes per rolling 24 hours</span><input name="max_publishes_per_day" type="number" min="1" max="10" step="1" value="${Math.min(10, Math.max(1, cap))}" required></label><label class="telegram-automation-confirm"><input name="confirm_client_owned_execution" type="checkbox" required> <span>${telegramNeedsReview() ? 'I authorize Partizan to prepare Telegram drafts. Each comment still requires my review and exact-text confirmation before sending from this connected account. I can pause or revoke this permission at any time.' : 'I explicitly authorize Partizan to prepare, approve and publish eligible Telegram distribution actions from this connected account within the selected daily limit. I can pause or revoke this at any time.'}</span></label><label class="telegram-automation-confirm"><input name="allow_community_joins" type="checkbox"${automation.allow_community_joins === true ? ' checked' : ''}> <span>Allow Partizan to join relevant public Telegram groups automatically when required, after checking community rules and account permissions (maximum 3 joins per day).</span></label><div class="channel-connection-actions"><button class="button button-primary" type="submit"${disabled}${status === 'ENABLED' ? ' data-i18n="Сохранить настройки разрешения"' : ''}>${escapeHtml(buttonLabel)}</button></div></form>`;
    const disableJoins = automation.allow_community_joins === true
      ? `<button class="button button-secondary" type="button" data-telegram-joins-disable>${tr('Turn off automatic joins', 'Отключить автовступления')}</button>`
      : '';
    if (status === 'ENABLED') {
      return `<div class="telegram-automation-panel"><header><div><strong>Telegram automation</strong><small>${tr(`Up to ${cap} confirmed publish${cap === 1 ? '' : 'es'} per rolling 24 hours`, `Лимит подтверждённых публикаций за 24 часа: ${cap}`)}</small></div><span class="channel-detail-status ${statusClass}">${escapeHtml(statusLabel)}</span></header><div class="channel-connection-actions"><button class="button button-secondary" type="button" data-telegram-automation-pause>Pause automation</button><button class="button button-secondary" type="button" data-telegram-automation-revoke>Revoke automation</button></div><p class="channel-review-policy" role="status">${escapeHtml(telegramReviewCopy())}</p><p class="channel-safe-note">${tr('Saved permission and per-comment review are separate settings. Automatic community joins: ', 'Сохранённое разрешение и согласование каждого комментария — отдельные настройки. Автоматическое вступление в группы: ')}${automation.allow_community_joins ? tr('enabled (up to 3/day)', 'включено (до 3 в сутки)') : tr('disabled', 'выключено')}.${tr(' Community rules and account restrictions still apply.', ' Правила групп и ограничения аккаунта по-прежнему действуют.')}</p>${disableJoins}<details class="telegram-grant-edit"><summary data-i18n="Изменить разрешение и лимиты">Edit permission and limits</summary>${form}</details>${blockersHtml}</div>`;
    }
    return `<div class="telegram-automation-panel"><header><div><strong>Telegram automation</strong><small>${telegramNeedsReview() ? 'Authorize draft preparation with manual review' : 'Explicitly authorize bounded client-owned publishing'}</small></div><span class="channel-detail-status ${statusClass}">${escapeHtml(statusLabel)}</span></header>${disableJoins}${form}${blockersHtml}<p class="channel-review-policy" role="status">${escapeHtml(telegramReviewCopy())}</p><p class="channel-safe-note">This authorization does not publish immediately. Target, content, connection health, duplicate guards, daily limits and provider readiness are re-checked at publish time.</p></div>`;
  };

  const telegramConnectionHtml = (channel) => {
    const mode = clientOwnedMode(channel);
    if (!mode?.available) {
      return `<div class="channel-connection-box"><h4>Telegram customer account</h4><p>${escapeHtml(mode?.blocker || 'Client-owned Telegram publishing is not available yet.')}</p></div>`;
    }
    const connection = connectionFor('TELEGRAM');
    if (connection?.status === 'ACTIVE') {
      const label = connection.display_name || (connection.username ? `@${connection.username}` : 'Telegram account');
      return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong${connection.display_name || connection.username ? ' data-i18n-ignore' : ''}>${escapeHtml(label)}</strong><small>Connected for client-owned Telegram execution</small></div><span class="channel-detail-status connected">Connected</span></div><div class="channel-connection-actions"><button class="button button-secondary" type="button" data-disconnect-channel="TELEGRAM">Disconnect</button></div><p class="channel-safe-note">Connection grants access only. Manual client-owned publishes still require an approved action and explicit per-item confirmation.</p>${telegramAutomationHtml()}</div>`;
    }
    if (telegramChallenge) {
      const passwordField = telegramChallenge.status === 'PASSWORD_REQUIRED'
        ? '<input name="password" type="password" autocomplete="current-password" placeholder="2FA password" required>'
        : '<input name="password" type="password" autocomplete="current-password" placeholder="2FA password (only if requested)">';
      return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong>Confirm Telegram login</strong><small${telegramChallenge.phone_hint ? ' data-i18n-ignore' : ''}>${escapeHtml(telegramChallenge.phone_hint || 'Code sent')}</small></div><span class="channel-detail-status needs">${escapeHtml(telegramChallenge.status)}</span></div><form class="channel-inline-form telegram-confirm" data-telegram-confirm><input name="code" inputmode="numeric" autocomplete="one-time-code" placeholder="Telegram code" required>${passwordField}<button class="button button-primary" type="submit">Confirm</button></form><p class="channel-safe-note">The code and 2FA password are sent only to the connection endpoint and are never persisted in this page.</p></div>`;
    }
    return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong>Connect Telegram</strong><small>Use your own Telegram account only when a recommended action needs it.</small></div><span class="channel-detail-status needs">Not connected</span></div><form class="channel-inline-form" data-telegram-start><input name="phone_number" type="tel" autocomplete="tel" placeholder="+15551234567" required><button class="button button-primary" type="submit">Send code</button></form><p class="channel-safe-note">Connecting does not authorize a publish. Partizan still needs a prepared approved action before using this account.</p></div>`;
  };

  const telegramManageHtml = (channel) => {
    const paused = workspaceData?.projectId === currentProjectId()
      && workspaceData.data.autopilot?.autopilot_status === 'PAUSED';
    const modeLabels = { AUTO: tr('Enabled','Включено'), RESEARCH_ONLY: tr('Research only','Только поиск'), OFF: tr('Off','Выключено') };
    let title = 'Project status unavailable';
    let copy = 'The current project state could not be read. Reopen Telegram to retry.';
    if (paused) {
      title = 'Partizan is paused';
      copy = channel.mode === 'AUTO' ? 'Telegram is enabled, but new automatic acquisition is paused for this project.'
        : channel.mode === 'OFF'
          ? tr('Telegram is off. Resuming Partizan keeps this Telegram mode.', 'Telegram выключен. После возобновления Partizan этот режим Telegram сохранится.')
          : tr('Telegram is in research-only mode. Resuming Partizan keeps this Telegram mode.', 'Telegram работает только в режиме поиска. После возобновления Partizan этот режим Telegram сохранится.');
    } else if (channel.mode === 'OFF') {
      title = 'Telegram is off'; copy = 'Telegram is excluded from new automatic activity. Saved results and history remain available.';
    } else if (channel.mode === 'RESEARCH_ONLY') {
      title = 'Research only'; copy = 'Partizan can explore Telegram opportunities without publishing.';
    } else if (channel.publisher_mode === 'MANUAL') {
      title = 'Manual publishing selected'; copy = 'Partizan can research Telegram. Choose a connected account in Publishing & limits for account-based execution.';
    } else if (connectionReadErrors.has('TELEGRAM')) {
      title = 'Connection status unavailable'; copy = 'Telegram account status could not be read. Reopen Telegram to retry.';
    } else if (channel.connected === false || connectionFor('TELEGRAM')?.status === 'DISCONNECTED') {
      title = 'Connect Telegram to continue'; copy = 'Connect your account for account-based activity. Public-source research may continue.';
    } else if (automationReadFailed) {
      title = 'Publishing policy unavailable'; copy = 'The saved publishing permission and review policy could not be read. Reopen Telegram to retry.';
    } else if (telegramAutomation?.status && telegramAutomation.status !== 'ENABLED') {
      title = telegramPermissionLabel(telegramAutomation.status);
      copy = 'Review the account permission in Publishing & limits.';
    } else if (channel.execution_ready === false || telegramAutomation?.readiness_ok === false) {
      title = 'Setup needs attention'; copy = channel.execution_blocker || 'Check publishing permissions and account setup below.';
    } else if (projectActivity() === 'NOT_CONFIGURED' || projectActivity() === 'REVOKED') {
      title = 'Project inactive'; copy = 'The saved channel settings apply when the project is running.';
    } else if (projectActivity() === 'RESEARCHING') {
      title = 'Research only'; copy = 'Partizan can explore Telegram opportunities without publishing.';
    } else if (projectActivity() === 'ACTIVE' && telegramAutomation?.status === 'ENABLED') {
      title = telegramNeedsReview() ? 'Manual approval required' : 'Automatic acquisition enabled'; copy = telegramNeedsReview() ? 'Telegram is enabled for finding opportunities and preparing drafts. Each comment requires your review and exact-text confirmation before sending.' : 'Telegram is enabled. Eligible actions still need the usual execution checks and limits.';
    }
    const connection = connectionFor('TELEGRAM');
    const connected = connection?.status === 'ACTIVE';
    const account = connected ? `<section class="channel-manage-account"><h3>Telegram account</h3><div class="channel-manage-account-row"><span class="channel-manage-avatar" aria-hidden="true">${escapeHtml((connection.display_name || connection.username || 'T').slice(0, 1))}</span><div><strong>${escapeHtml(connection.display_name || 'Telegram account')}</strong>${connection.username ? `<small>@${escapeHtml(connection.username)}</small>` : ''}</div><span class="channel-manage-connected">Connected</span></div><p>${channel.publisher_mode === 'CLIENT_OWNED' ? 'Messages are published from this account.' : 'Account connected. The selected publishing mode determines who sends messages.'}</p><details><summary>Account connection</summary><button type="button" class="text-button" data-disconnect-channel="TELEGRAM">Disconnect Telegram</button></details></section>`
      : `<section class="channel-manage-account"><h3>Telegram account</h3>${connectionReadErrors.has('TELEGRAM') ? '<p class="channel-manage-error">Account status could not be read. Reopen Telegram to retry.</p>' : telegramConnectionHtml(channel)}</section>`;
    const publishingCopy = channel.publisher_mode === 'MANUAL'
      ? 'You publish messages yourself. Automatic sending from your account is not enabled.'
      : channel.execution_blocker || publisherMode(channel, channel.publisher_mode)?.blocker
        || 'Use the selected account for eligible Telegram messages.';
    const selected = telegramModeDraft || channel.mode;
    const stale = telegramModeDraft && telegramModeBase !== channel.mode;
    const options = [
      ['AUTO', automationReadFailed ? 'Enabled channel' : telegramNeedsReview() ? 'Find opportunities & prepare drafts' : 'Automatic acquisition', automationReadFailed ? 'Publishing permission and review policy could not be read. Reopen Telegram to retry.' : telegramNeedsReview() ? 'Prepare eligible comments for your approval. Nothing is sent without your per-comment confirmation.' : 'Find opportunities and publish when the project is running and execution checks pass.'],
      ['RESEARCH_ONLY', 'Research only', 'Explore opportunities without publishing.'],
      ['OFF', 'Off', 'Exclude Telegram from new automatic activity. Keep saved results and history.'],
    ].map(([value, label, description]) => `<label><input type="radio" name="telegram_mode" value="${value}"${selected === value ? ' checked' : ''}${telegramModeSaving ? ' disabled' : ''}><span><strong>${label}</strong><small>${description}</small></span></label>`).join('');
    return `<section class="channel-manage-telegram" aria-labelledby="channel-manage-title"><button type="button" class="text-button channel-manage-back" data-telegram-manage-back${telegramModeSaving ? ' disabled' : ''}>← All channels</button><header><div><h2 id="channel-manage-title" tabindex="-1">Telegram</h2><p>Account, activity and publishing settings.</p></div><span class="channel-manage-badge">${escapeHtml(modeLabels[channel.mode] || 'Unavailable')}</span></header><section class="channel-manage-status" aria-live="polite"><h3>${escapeHtml(title)}</h3><p>${escapeHtml(copy)}</p>${paused ? '<small>Resume Partizan from Home when you are ready.</small>' : ''}</section>${account}${workspaceData?.data?.performance?.periods?.['7']?.acquisition ? `<div class="v3-channel-assets"><button class="text-button" type="button" data-v3-profile>Profile &amp; stories →</button></div><div class="channel-manage-promotion"><strong>Promotion</strong>${overviewControl(channel)}</div><details class="channel-manage-advanced"><summary>Advanced research mode</summary>` : ''}<form data-telegram-channel-mode><fieldset${telegramModeSaving ? ' disabled' : ''}><legend>How Partizan uses Telegram</legend><div class="channel-manage-modes">${options}</div></fieldset><div class="channel-manage-save"><span role="status">${escapeHtml(stale ? 'Settings changed. Reopen Telegram before saving.' : telegramModeMessage || (telegramModeDraft ? 'Unsaved changes' : 'Settings are up to date'))}</span><button class="button button-primary" type="submit"${!telegramModeDraft || telegramModeSaving || stale ? ' disabled' : ''}>${telegramModeSaving ? 'Saving…' : 'Save changes'}</button></div></form>${workspaceData?.data?.performance?.periods?.['7']?.acquisition ? '</details>' : ''}<details class="channel-manage-limits"><summary>Publishing &amp; limits</summary><label class="channel-manage-publisher">Account used for publishing<select class="channel-publisher-select" data-platform="TELEGRAM" aria-label="Telegram execution mode">${modeOptions(channel)}</select></label><p>${escapeHtml(publishingCopy)}</p>${connected ? telegramAutomationHtml() : '<p>Connect Telegram to view publishing permission and limits.</p>'}</details></section>`;
  };

  const applyManageView = () => {
    const managing = ['TELEGRAM', 'INSTAGRAM'].includes(focusedPlatform);
    const tab = document.querySelector('[data-tab-panel="channels"]');
    tab.classList.toggle('is-managing-telegram', focusedPlatform === 'TELEGRAM');
    tab.classList.toggle('is-managing-meta', focusedPlatform === 'INSTAGRAM');
    tableBody.querySelectorAll(':scope > tr').forEach(row => {
      row.hidden = managing && row.dataset.executionPlatform !== focusedPlatform;
    });
    if (managing) {
      const details = $('design-channel-details'); if (details) details.open = true;
    }
  };

  const redditConnectionHtml = (channel) => {
    const mode = clientOwnedMode(channel);
    if (!mode?.available) {
      return `<div class="channel-connection-box"><h4>Reddit customer account</h4><p>${escapeHtml(mode?.blocker || 'Client-owned Reddit publishing is not available yet.')}</p></div>`;
    }
    const connection = connectionFor('REDDIT');
    if (connection?.status === 'ACTIVE') {
      const scopes = Array.isArray(connection.scopes) && connection.scopes.length ? connection.scopes.join(', ') : 'verified scopes';
      return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong${connection.username ? ' data-i18n-ignore' : ''}>${escapeHtml(connection.username ? `u/${connection.username}` : 'Reddit account')}</strong><small${Array.isArray(connection.scopes) && connection.scopes.length ? ' data-i18n-ignore' : ''}>${escapeHtml(scopes)}</small></div><span class="channel-detail-status connected">Connected</span></div><div class="channel-connection-actions"><button class="button button-secondary" type="button" data-disconnect-channel="REDDIT">Disconnect</button></div><p class="channel-safe-note">OAuth access never overrides subreddit policy. Ambiguous or stale policy remains fail-closed, and each publish still needs explicit confirmation.</p></div>`;
    }
    return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong>Connect Reddit</strong><small>Authorize the customer-owned OAuth scopes required by the backend.</small></div><span class="channel-detail-status needs">Not connected</span></div><div class="channel-connection-actions"><button class="button button-primary" type="button" data-connect-channel="REDDIT">Connect Reddit →</button></div><p class="channel-safe-note">Connection does not mean permission to post. Community policy and explicit publish confirmation remain separate gates.</p></div>`;
  };

  const connectionHtml = (channel, includePreview = true) => {
    if (partizanMeta(channel)) {
      const verified = channel.meta_payment_setup_ready === true;
      const setupNote = channel.meta_account_mode === 'PARTIZAN_MANAGED' ? channel.execution_blocker : null;
      const placement = channel.meta_delivery?.placement;
      const options = [
        ['FACEBOOK', 'Facebook'],
        ['INSTAGRAM', 'Instagram'],
        ['BOTH', tr('Facebook and Instagram', 'Facebook и Instagram')],
      ].map(([value, label]) => `<option value="${value}" ${placement === value ? 'selected' : ''}>${label}</option>`).join('');
      return `<div class="channel-connection-box">
        <div class="channel-connection-head">
          <div><strong>${tr('Partizan advertising account', 'Рекламный аккаунт Partizan')}</strong><small>${tr('You do not need to connect a Meta account', 'Подключать свой аккаунт Meta не нужно')}</small></div>
          <span class="channel-detail-status ${verified ? 'connected' : 'needs'}">${verified ? tr('Setup verified', 'Настройка проверена') : tr('Setup pending', 'Ожидает настройки')}</span>
        </div>
        <label>${tr('Ad placements', 'Размещение')}
          <select data-meta-placement>
            <option value="" disabled ${placement ? '' : 'selected'}>${tr('Choose placements', 'Выберите площадки')}</option>
            ${options}
          </select>
        </label>
        <p>${tr('Meta optimizes for link clicks.', 'Meta оптимизирует рекламу по переходам по ссылке.')}</p>
        ${includePreview ? previewLink(channel) : ''}
        ${setupNote ? `<p data-service-copy>${escapeHtml(setupNote)}</p>` : ''}
      </div>`;
    }
    if (channel.publisher_mode === 'PARTIZAN_MANAGED') {
      const managed = managedMode(channel);
      return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong>Partizan Managed Distribution</strong><small>Customer-safe managed fulfillment</small></div><span class="channel-detail-status ${managed?.available ? 'connected' : 'needs'}">${managed?.available ? 'Available' : 'Unavailable'}</span></div><p>${escapeHtml(managed?.available ? 'Partizan can fulfill an eligible approved action through authorized managed inventory. Internal publisher identity stays private.' : (managed?.blocker || 'Managed distribution is not available for this channel.'))}</p></div>`;
    }
    if (channel.publisher_mode !== 'CLIENT_OWNED') {
      return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong>Manual execution</strong><small>No account access required</small></div><span class="channel-detail-status enabled">Manual</span></div><p>Research remains available. You perform the external action yourself; Partizan does not publish from an account in this mode.</p></div>`;
    }
    if (channel.platform === 'TELEGRAM') return telegramConnectionHtml(channel);
    if (channel.platform === 'REDDIT') return redditConnectionHtml(channel);
    if (channel.platform === 'INSTAGRAM') {
      const connected = channel.connected === true;
      return `<div class="channel-connection-box"><div class="channel-connection-head"><div><strong>Instagram & Facebook</strong><small>${escapeHtml(connected ? 'Customer Meta access connected' : (channel.execution_blocker || 'Connect Meta when an eligible action needs it'))}</small></div><span class="channel-detail-status ${connected ? 'connected' : 'needs'}">${connected ? 'Connected' : 'Not connected'}</span></div>${connected ? '' : '<div class="channel-connection-actions"><button class="button button-primary" type="button" data-connect-channel="INSTAGRAM">Connect Meta →</button></div>'}</div>`;
    }
    return `<div class="channel-connection-box"><h4>${escapeHtml(channel.label)} account</h4><p>${escapeHtml(channel.execution_blocker || 'Customer-owned execution is not configured for this channel.')}</p></div>`;
  };

  const projectActivity = () => workspaceData?.projectId === currentProjectId()
    ? workspaceData?.data?.autopilot?.autopilot_status : null;

  const telegramPermissionLabel = status => ({
    DISABLED: tr('Permission off', 'Разрешение выключено'), PAUSED: tr('Permission paused', 'Разрешение на паузе'), REVOKED: tr('Permission revoked', 'Разрешение отозвано'),
  })[status] || tr('Permission unavailable', 'Разрешение неизвестно');

  const isMetaPreparation = channel => partizanMeta(channel) && channel.mode !== 'AUTO';

  function savedMode(channel) {
    if (isMetaPreparation(channel)) return channel.meta_ad_preview_enabled ? tr('Ad preparation', 'Подготовка объявления') : tr('Off', 'Выключено');
    if (channel.mode === 'OFF') return tr('Off', 'Выключено');
    if (channel.mode === 'RESEARCH_ONLY') return tr('Research only', 'Только поиск');
    if (channel.publisher_mode === 'MANUAL') return tr('Manual publishing', 'Публикация вручную');
    if (channel.platform === 'TELEGRAM' && telegramAutomation?.status) {
      return telegramNeedsReview() ? tr('After approval', 'После согласования') : tr('Automatic publishing', 'Автоматическая публикация');
    }
    return tr('Promotion enabled', 'Продвижение включено');
  }

  function liveStatus(channel) {
    if (isMetaPreparation(channel)) {
      if (channel.meta_ad_preview_available) return [tr('Preview available', 'Предпросмотр доступен'), 'ready'];
      return channel.meta_ad_preview_enabled ? [tr('Preparation enabled', 'Подготовка включена'), 'ready'] : [tr('Off', 'Выключено'), ''];
    }
    if (!channelEnabled(channel)) return [tr('Off', 'Выключено'), ''];
    const project = projectActivity();
    if (project === 'PAUSED') return [tr('Project paused', 'Проект на паузе'), ''];
    if (project !== 'ACTIVE' && project !== 'RESEARCHING') {
      return [project === 'NOT_CONFIGURED' || project === 'REVOKED' ? tr('Project inactive', 'Проект не запущен') : tr('Status unavailable', 'Статус неизвестен'), ''];
    }
    if (channel.mode === 'RESEARCH_ONLY' || project === 'RESEARCHING') return [tr('Research only', 'Только поиск'), ''];
    if (channel.publisher_mode === 'MANUAL') return [tr('Manual publishing', 'Публикация вручную'), ''];
    if (channel.platform === 'TELEGRAM' && channel.publisher_mode === 'CLIENT_OWNED') {
      if (connectionReadErrors.has('TELEGRAM')) return [tr('Account status unavailable', 'Статус аккаунта неизвестен'), ''];
      if (!connectionActive('TELEGRAM') || channel.connected === false) return [tr('Needs connection', 'Подключите аккаунт'), ''];
      if (automationReadFailed || telegramAutomation?.status !== 'ENABLED') {
        return [telegramPermissionLabel(telegramAutomation?.status), ''];
      }
      if (channel.execution_ready !== true || telegramAutomation.readiness_ok !== true) return [tr('Setup needs attention', 'Проверьте настройки'), ''];
      return [telegramNeedsReview() ? tr('Draft preparation enabled', 'Подготовка черновиков включена') : tr('Ready to publish', 'Готово к публикации'), 'ready'];
    }
    if (channel.execution_ready !== true) return [tr('Setup needs attention', 'Проверьте настройки'), ''];
    return canPublish(channel) ? [tr('Ready to publish', 'Готово к публикации'), 'ready']
      : [tr('Setup needs attention', 'Проверьте настройки'), ''];
  }

  const fact = (label, value) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`;

  function channelFacts(channel) {
    const rows = [fact(tr('Selected mode', 'Выбранный режим'), savedMode(channel))];
    if (channel.platform === 'TELEGRAM') {
      const account = connectionFor('TELEGRAM');
      const sender = channel.publisher_mode === 'MANUAL' ? tr('You publish manually', 'Вы публикуете вручную')
        : connectionReadErrors.has('TELEGRAM') ? tr('Account status unavailable', 'Статус аккаунта неизвестен')
        : connectionActive('TELEGRAM') ? (account.username ? `@${account.username}` : account.display_name || tr('Connected account', 'Подключённый аккаунт'))
        : tr('No account connected', 'Аккаунт не подключён');
      const permission = telegramAutomation;
      const cap = permission?.max_publishes_per_day;
      let joins = tr('Permission unavailable', 'Разрешение неизвестно');
      if (permission?.status === 'ENABLED') joins = permission.allow_community_joins === true ? tr('Up to 3 per day', 'До 3 в сутки') : tr('Off', 'Выключено');
      else if (permission?.status) joins = telegramPermissionLabel(permission.status);
      rows.push(fact(tr('Sender', 'Отправитель'), sender), fact(tr('Joining groups', 'Вступление в группы'), joins),
        fact(tr('Publish limit per 24 hours', 'Лимит публикаций за 24 часа'), Number.isInteger(cap) && permission.status !== 'DISABLED' ? cap : '—'));
    } else if (channel.platform === 'INSTAGRAM') {
      const placement = { FACEBOOK: 'Facebook', INSTAGRAM: 'Instagram', BOTH: tr('Facebook and Instagram', 'Facebook и Instagram') };
      rows.push(fact(tr('Ad placements', 'Размещение'), placement[channel.meta_delivery?.placement] || tr('Not selected', 'Не выбрано')),
        fact(tr('Ad creative', 'Объявление'), channel.meta_ad_preview_available ? tr('Preview available', 'Предпросмотр доступен') : tr('No saved preview', 'Ещё не подготовлено')),
        fact(tr('Spend', 'Расходы'), channel.spend_usd == null ? '—' : money(channel.spend_usd)));
    }
    return rows.join('');
  }

  function metaManageHtml(channel) {
    const [status] = liveStatus(channel);
    const preparing = isMetaPreparation(channel);
    const toggle = overviewControl(channel, true);
    const preview = previewLink(channel) + previewLink(channel, true);
    const managed = channel.meta_account_mode === 'PARTIZAN_MANAGED';
    const paused = projectActivity() === 'PAUSED';
    return `<section class="channel-manage-meta" aria-labelledby="channel-manage-title">
      <button type="button" class="text-button channel-manage-back" data-meta-manage-back>← ${tr('All channels', 'Все каналы')}</button>
      <header><div><h2 id="channel-manage-title" tabindex="-1">${escapeHtml(channelTitle(channel))}</h2><p>${tr('Ad creative, placements and account settings.', 'Объявление, размещение и настройки аккаунта.')}</p></div>
      <span class="channel-manage-badge">${escapeHtml(savedMode(channel))}</span></header>
      <section class="channel-manage-status" aria-live="polite"><h3>${escapeHtml(status)}</h3>
        <p>${preparing ? tr('Ad preparation and viewing saved drafts do not launch a paid campaign.', 'Подготовка и просмотр черновиков не запускают платную кампанию.') : tr('Saved settings apply subject to account readiness and project status.', 'Сохранённые настройки действуют с учётом готовности аккаунта и статуса проекта.')}</p>
        ${paused ? `<small>${tr('Project is paused. Resume Partizan from Home when ready.', 'Проект на паузе. Возобновите работу Partizan на главной, когда будете готовы.')}</small>` : ''}
      </section>
      ${toggle ? `<div class="channel-manage-promotion"><strong>${preparing ? tr('Ad preparation', 'Подготовка объявления') : tr('Promotion', 'Продвижение')}</strong>${toggle}</div>` : ''}
      <section class="channel-manage-meta-section"><h3>${tr('Ad draft', 'Черновик объявления')}</h3>
        <p>${channel.meta_ad_preview_available ? tr('Review the saved ad and its version before providing feedback.', 'Посмотрите сохранённое объявление и его версию перед тем, как оставить отзыв.') : tr('No saved ad preview yet.', 'Сохранённого черновика пока нет.')}</p>
        ${preview ? `<div class="channel-manage-meta-preview">${preview}</div>` : ''}
      </section>
      <section class="channel-manage-meta-section"><h3>${tr('Account and placements', 'Аккаунт и размещение')}</h3>${connectionHtml(channel, false)}</section>
      <details class="channel-manage-meta-advanced"><summary>${tr('Execution settings', 'Настройки работы')}</summary>
        ${managed ? `<p>${tr('Advertising is managed by Partizan.', 'Рекламой управляет Partizan.')}</p>`
          : `<label class="channel-manage-publisher">${tr('Account used for publishing', 'Аккаунт для публикаций')}<select class="channel-publisher-select" data-platform="INSTAGRAM" aria-label="${tr('Meta execution mode', 'Режим работы Meta')}">${modeOptions(channel)}</select></label>`}
        <p class="channel-mode-blocker" data-service-copy>${escapeHtml(modeBlocker(channel))}</p><div class="channel-capabilities">${capabilitiesHtml(channel)}</div>
      </details>
    </section>`;
  }

  const channelTitle = channel => channel.platform === 'INSTAGRAM' && channel.label === 'Instagram & Facebook'
    ? tr(channel.label, 'Instagram и Facebook') : channel.label;

  function channelCard(channel) {
    const [status, tone] = liveStatus(channel);
    const description = channel.platform === 'TELEGRAM' ? tr('Discussion replies and messages in relevant groups.', 'Ответы в обсуждениях и сообщения в подходящих группах.')
      : channel.platform === 'INSTAGRAM' ? tr('Creative, placements and feedback for Meta ads.', 'Объявление, выбор площадок и обратная связь для рекламы в Meta.') : '';
    const links = previewLink(channel) + previewLink(channel, true);
    return `<article class="channel-snapshot-row" data-platform="${escapeHtml(channel.platform)}">
      <div class="channel-snapshot-name"><strong>${escapeHtml(channelTitle(channel))}</strong>${description ? `<small>${escapeHtml(description)}</small>` : ''}</div>
      <div class="channel-live-status${tone ? ' is-ready' : ''}">${escapeHtml(status)}</div>
      <dl class="channel-facts">${channelFacts(channel)}</dl>
      <div class="channel-card-controls">${overviewControl(channel)}</div>
      ${links ? `<div class="channel-card-preview">${links}</div>` : ''}
    </article>`;
  }

  const sortedChannels = channels => {
    const priority = { TELEGRAM: 0, INSTAGRAM: 1 };
    return [...channels].sort((a, b) => ((priority[a.platform] ?? 2) - (priority[b.platform] ?? 2))
      || a.label.localeCompare(b.label));
  };

  const renderOverview = channels => {
    const showUnavailable = ['TELEGRAM','INSTAGRAM','REDDIT','TIKTOK'].every(id => channels.some(c => c.platform === id))
      && !channels.some(c => /google/i.test(c.platform) || /google ads/i.test(c.label));
    const unavailable = showUnavailable ? `<aside class="v5-disabled-channel"><strong>Google Ads</strong>
      <span>${tr('Unavailable for this project','Недоступно для этого проекта')}</span></aside>` : '';
    const contents = channels.length ? sortedChannels(channels).map(channelCard).join('') + unavailable
      : '<div class="channel-snapshot-empty">No channel data yet.</div>';
    if (overviewSignature === contents && snapshot.firstElementChild?.dataset.channelOverview === 'true') return;
    overviewSignature = contents;
    snapshot.innerHTML = contents;
    if (snapshot.firstElementChild) snapshot.firstElementChild.dataset.channelOverview = 'true';
    window.dispatchEvent(new CustomEvent('partizan:channel-overview-rendered', { detail: { projectId: channelReadProject } }));
  };

  window.PartizanChannels = {
    reviewBlocker,
    deliveryNotice,
    groupLabel,
    priceNotice,
    refreshDrafts() { scheduleReviewRead(); },
    actionDestinationName(action, projectId) {
      return action && projectId === currentProjectId() ? actionDestinationName(action) : null;
    },
    overview(projectId) {
      if (!projectId || channelReadProject !== projectId || !overviewSignature) return null;
      return sortedChannels(latestChannels).map(channel => ({
        platform: channel.platform, title: channelTitle(channel), status: liveStatus(channel)[0],
      }));
    },
  };

  const settingsUnavailable = platform => {
    if (!['INSTAGRAM', 'TELEGRAM'].includes(platform)) {
      return `<tr data-execution-platform="${escapeHtml(platform || '')}"><td colspan="7"><p role="alert">${tr('Channel settings could not be read. Reopen the channel to retry.', 'Не удалось прочитать настройки канала. Откройте канал ещё раз.')}</p></td></tr>`;
    }
    const meta = platform === 'INSTAGRAM';
    return `<tr data-execution-platform="${platform}"><td colspan="7"><section class="channel-manage-${meta ? 'meta' : 'telegram'}"><button type="button" class="text-button channel-manage-back" data-${meta ? 'meta' : 'telegram'}-manage-back>← ${tr('All channels', 'Все каналы')}</button><p role="alert">${meta ? tr('Meta settings could not be read. Reopen Meta to retry.', 'Не удалось прочитать настройки Meta. Откройте Meta ещё раз.') : tr('Telegram settings could not be read. Reopen Telegram to retry.', 'Не удалось прочитать настройки Telegram. Откройте Telegram ещё раз.')}</p></section></td></tr>`;
  };

  const renderDetails = (channels) => {
    // Keep an overview cache for reading, but never recreate editable settings
    // from a failed current read (including relocalization and DOM observers).
    if (channelDetailsReadFailed) {
      tableBody.innerHTML = settingsUnavailable(focusedPlatform);
      applyManageView();
      return;
    }
    const expandedLimits = tableBody.querySelector('.channel-manage-limits')?.open === true;
    const expandedAccount = tableBody.querySelector('.channel-manage-account details')?.open === true;
    const expandedMeta = tableBody.querySelector('.channel-manage-meta-advanced')?.open === true;
    tableBody.innerHTML = channels.map((channel) => {
      if (focusedPlatform === 'INSTAGRAM' && channel.platform === 'INSTAGRAM') {
        return `<tr class="channel-execution-row" data-execution-platform="INSTAGRAM"><td colspan="7"><div class="channel-execution-panel">${metaManageHtml(channel)}</div></td></tr>`;
      }
      if (focusedPlatform === 'TELEGRAM' && channel.platform === 'TELEGRAM') {
        return `<tr class="channel-execution-row" data-execution-platform="TELEGRAM"><td colspan="7"><div class="channel-execution-panel">${telegramManageHtml(channel)}</div></td></tr>`;
      }
      const [status, statusClass] = detailStatus(channel);
      const spendClass = channel.spend_usd ? 'channel-metric' : 'channel-zero';
      const focused = focusedPlatform === channel.platform ? ' is-focused' : '';
      const publisherControl = channel.meta_account_mode === 'PARTIZAN_MANAGED'
        ? '<p>Advertising is managed by Partizan.</p>'
        : `<select class="channel-publisher-select" data-platform="${escapeHtml(channel.platform)}" aria-label="${escapeHtml(channel.label)} execution mode">${modeOptions(channel)}</select>`;
      return `<tr class="${channelEnabled(channel) ? '' : 'channel-off'}" data-platform="${escapeHtml(channel.platform)}"><td class="channel-name"><strong>${escapeHtml(channel.label)}</strong><small>${escapeHtml(channelSubline(channel))}</small></td><td><span class="channel-detail-status ${statusClass}">${escapeHtml(status)}</span></td><td class="${spendClass}">${money(channel.spend_usd)}</td><td class="${channel.paid_customers ? 'channel-metric' : 'channel-zero'}">${channel.paid_customers}</td><td class="${channel.cac_usd == null ? 'channel-zero' : 'channel-metric'}">${channel.cac_usd == null ? '—' : money(channel.cac_usd)}</td><td class="${channel.revenue_usd ? 'channel-metric' : 'channel-zero'}">${money(channel.revenue_usd)}</td><td class="${channel.roas == null ? 'channel-zero' : 'channel-metric'}">${roas(channel.roas)}</td></tr><tr class="channel-execution-row" data-execution-platform="${escapeHtml(channel.platform)}"><td colspan="7"><div class="channel-execution-panel${focused}"><div class="channel-mode-box"><h4>How this channel should execute</h4>${publisherControl}<p class="channel-mode-blocker" data-service-copy>${escapeHtml(modeBlocker(channel))}</p><div class="channel-capabilities">${capabilitiesHtml(channel)}</div></div>${connectionHtml(channel)}</div></td></tr>`;
    }).join('');
    if (focusedPlatform === 'INSTAGRAM' && !channels.some(channel => channel.platform === 'INSTAGRAM')) {
      tableBody.innerHTML = settingsUnavailable('INSTAGRAM');
    }
    if (expandedMeta && tableBody.querySelector('.channel-manage-meta-advanced')) tableBody.querySelector('.channel-manage-meta-advanced').open = true;
    if (expandedLimits && tableBody.querySelector('.channel-manage-limits')) tableBody.querySelector('.channel-manage-limits').open = true;
    if (expandedAccount && tableBody.querySelector('.channel-manage-account details')) tableBody.querySelector('.channel-manage-account details').open = true;
    applyManageView();
  };

  const polishDetailsCopy = () => {
    const card = document.querySelector('.channels-card');
    if (!card) return;
    const title = card.querySelector('.channels-head h2');
    const copy = card.querySelector('.section-copy');
    const legend = card.querySelector('.channel-legend, .channels-summary');
    const header = card.querySelector('thead th:nth-child(2)');
    const note = card.querySelector('.note');
    if (title) title.textContent = 'Choose where Partizan researches — and who executes';
    if (copy) copy.textContent = 'Research can stay on without account access. For execution, choose manual, your connected account, or Partizan Managed only when the backend says that mode is available.';
    if (header) header.textContent = 'Status';
    if (legend) {
      legend.className = 'channels-summary';
      legend.innerHTML = '<span><b>Manual</b> you execute</span><span><b>Use my account</b> client-owned access</span><span><b>Partizan Managed</b> only when live inventory is eligible</span>';
    }
    if (note) note.textContent = 'Connecting an account grants access only. Publishing still requires the existing action approval, platform policy and confirmation gates; turning a channel off keeps historical results visible.';
    const integrationNote = document.querySelector('.integrations-card > .note');
    if (integrationNote) integrationNote.textContent = 'Meta access is managed here. Telegram and Reddit customer-owned access is managed in Channels when a recommended action needs it.';
  };

  const fetchConnectionStates = async (channels, projectId) => {
    const connections = new Map(), errors = new Set();
    let automation = null, automationError = false;
    const tasks = [];
    let telegramModeAvailable = false;
    for (const channel of channels) {
      if (!['TELEGRAM', 'REDDIT'].includes(channel.platform)) continue;
      if (!clientOwnedMode(channel)) continue;
      const platform = channel.platform;
      if (platform === 'TELEGRAM') telegramModeAvailable = true;
      const endpoint = `/customer/workspace/${encodeURIComponent(projectId)}/${platform.toLowerCase()}/connection`;
      tasks.push(api(endpoint)
        .then((value) => connections.set(platform, value))
        .catch(() => errors.add(platform)));
    }
    if (telegramModeAvailable) {
      tasks.push(api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/automation`)
        .then((value) => { automation = value; })
        .catch(() => { automationError = true; }));
    }
    await Promise.all(tasks);
    return { connections, errors, automation, automationError };
  };

  const selectedModeFor = (platform) => latestChannels.find((item) => item.platform === platform)?.publisher_mode || 'MANUAL';
  const isPendingDraft = (action) => ['PREPARED', 'APPROVED'].includes(action?.action_status);
  const moscowTime = (value, locale, seconds = false) => {
    const date = typeof value === 'string' && new Date(value);
    if (!date || !Number.isFinite(date.getTime())) return '';
    return date.toLocaleString(locale, {day:'numeric', month:'short', hour:'2-digit', minute:'2-digit',
      second:seconds && date.getUTCSeconds() ? '2-digit' : undefined, timeZone:'Europe/Moscow'})
      + (locale === 'ru-RU' ? ' МСК' : ' MSK');
  };
  function groupLabel(action, title) {
    if (action.platform !== 'TELEGRAM' || !['STANDALONE_POST','REPLY'].includes(action.action_type)) return '';
    const url = safeActionTarget(action);
    const handle = url && ['t.me','telegram.me'].includes(url.host)
      && url.pathname.match(/^\/([a-z][a-z0-9_]{3,31})(?:\/\d+)?\/?$/i)?.[1];
    const name = handle && !/^(?:joinchat|share|proxy|login|addstickers|resolve|invoice|socks)$/i.test(handle)
      ? '@' + handle : '';
    const last = moscowTime(action.last_group_publication_at, tr('en-GB','ru-RU'));
    return [name !== title ? name : '', last ? tr('Last published here · ','Последняя публикация здесь · ') + last : '']
      .filter(Boolean).join(' · ');
  }
  function priceNotice(code, stars) {
    if (code === 'MESSAGE_PRICE_UNKNOWN') return [
      'Could not verify the message price. Sending is on hold.',
      'Не удалось проверить стоимость сообщения. Отправка приостановлена.',
    ];
    if (code !== 'PAID_MESSAGE_REQUIRED') return null;
    if (!Number.isSafeInteger(stars) || stars <= 0) return [
        'This group charges Telegram Stars per message. Free posting is unavailable.',
        'В группе нужно платить звёздами Telegram за каждое сообщение. Бесплатная отправка недоступна.'];
    const word = {one:'звезда', few:'звезды'}[new Intl.PluralRules('ru').select(stars)] || 'звёзд';
    return [`This group charges ${stars} ${stars === 1 ? 'Star' : 'Stars'} per message. Partizan will not pay automatically.`,
      `Цена сообщения в группе · ${stars} ${word} Telegram. Partizan не оплачивает отправку автоматически.`];
  }
  // Use only machine-readable results. An old approval or a missing receipt
  // never proves delivery, and the browser clock must not clear a server hold.
  function deliveryNotice(action) {
    if (action?.platform !== 'TELEGRAM' || action.action_status === 'EXECUTED') return null;
    const code = ['IN_PROGRESS','UNKNOWN'].includes(action.execution_outcome)
      ? 'DELIVERY_UNKNOWN' : action.delivery_status;
    const price = priceNotice(code, action.delivery_stars);
    if (price) return {title:code === 'MESSAGE_PRICE_UNKNOWN'
      ? ['Price unverified','Цена не подтверждена'] : ['Paid group','Платная группа'], help:price};
    switch (code) {
      case 'DELIVERY_UNKNOWN': return {
        uncertain:true, title:['Delivery unconfirmed','Доставка не подтверждена'],
        help:['Check the original destination in Telegram. Do not send again until delivery is verified.',
          'Проверьте исходную переписку в Telegram. Не повторяйте отправку до выяснения результата.'],
      };
      case 'COOLDOWN': {
        const en = moscowTime(action.delivery_retry_at, 'en-GB', true);
        const ru = moscowTime(action.delivery_retry_at, 'ru-RU', true);
        return {title:['Waiting between messages','Пауза между сообщениями'],
          help:en ? ['Earliest send time · ' + en, 'Отправка возможна не раньше ' + ru]
            : ['Wait for the sending interval to end.', 'Дождитесь окончания паузы между сообщениями.']};
      }
      case 'WRITE_FORBIDDEN':
      case 'ACCOUNT_BANNED_IN_COMMUNITY': return {
        title:['Writing unavailable','Отправка недоступна'],
        help:['The sending account cannot write here.', 'У выбранного аккаунта нет права писать сюда.'],
      };
      case 'FRESH_CONTEXT_REQUIRED': return {
        title:['Waiting for new activity','Ждём новой активности'],
        help:['Another message needs a new, relevant discussion in the group.',
          'Для следующего сообщения нужен новый повод в обсуждении группы.'],
      };
      case 'NOT_SENT': return {
        title:['No publication confirmed','Подтверждения публикации нет'],
        help:['The text was approved. Partizan has no confirmation of delivery.',
          'Текст одобрен. Подтверждения отправки в Telegram нет.'],
      };
      default: return null;
    }
  }
  const canCloseApproval = action => action?.platform === 'TELEGRAM' && action.action_status === 'APPROVED'
    && action.review_close_allowed === true && !deliveryNotice(action)?.uncertain
    && action.execution_outcome !== 'EXECUTED';
  // The queue, overview and detail dialog all describe the same action. A
  // positive group access check alone does not clear sender or plan blockers.
  const reviewBlockers = {
    TELEGRAM_ACCOUNT_CHANGED: {
      account: true, title: ['Telegram account changed', 'Аккаунт Telegram изменился'],
      help: ['Reconnect the account used for this draft in Telegram settings.', 'Подключите в настройках Telegram аккаунт, для которого подготовлен черновик.'],
    },
    TELEGRAM_ACCOUNT_REQUIRED: {
      account: true, title: ['Telegram account needed', 'Нужен аккаунт Telegram'],
      help: ['Check the connection in Telegram settings before reviewing this draft.', 'Проверьте подключение в настройках Telegram перед согласованием текста.'],
    },
    TELEGRAM_ACCOUNT_UNVERIFIED: {
      account: true, title: ['Sender not verified', 'Отправитель не подтверждён'],
      help: ['The sender for this draft could not be verified. Check the account in Telegram settings.', 'Не удалось подтвердить отправителя этого текста. Проверьте аккаунт в настройках Telegram.'],
    },
    GROUP_IDENTITY_REQUIRED: {
      title: ['Sender missing from group plan', 'Отправитель не включён в план группы'],
      help: ['The current plan does not include this sender for group messages. A group access check alone cannot enable sending.', 'Текущий план не предусматривает сообщения в группу от этого отправителя. Одной проверки прав в группе недостаточно.'],
    },
    TELEGRAM_LANGUAGE_MISMATCH: {
      title: ['Check the message language', 'Проверьте язык сообщения'],
      help: ['The message must match the discussion and the languages selected for this project. Edit or skip this draft.',
        'Язык сообщения должен совпадать с языком обсуждения и входить в список языков проекта. Исправьте текст или пропустите черновик.'],
    },
    TELEGRAM_LANGUAGE_UNVERIFIED: {
      title: ['Discussion language unconfirmed', 'Язык обсуждения не подтверждён'],
      help: ['The post or discussion could not be verified in a selected language. Wait for a new check or skip this draft.',
        'Не удалось подтвердить, что пост или обсуждение на одном из языков проекта. Дождитесь новой проверки или пропустите черновик.'],
    },
    TELEGRAM_COMMENT_RECHECK: {
      title: ['Comment needs another check', 'Комментарий ждёт повторной проверки'],
      help: ['This saved comment needs a fresh check of the post and the sender’s access before you can confirm it.',
        'Перед согласованием сохранённого комментария нужно заново проверить пост и права отправителя.'],
    },
    GROUP_PLAN_REQUIRED: {
      title: ['No current plan for this group', 'Нет действующего плана для группы'],
      help: ['This draft needs an active plan for this group before it can be reviewed.', 'Для согласования черновика нужен действующий план для этой группы.'],
    },
    GROUP_TARGET_UNVERIFIED: {
      title: ['Group not verified', 'Группа не подтверждена'],
      help: ['The saved destination could not be matched to a verified Telegram group.', 'Не удалось сопоставить сохранённый адрес с проверенной группой Telegram.'],
    },
    GROUP_DRAFT_OUTDATED: {
      title: ['Earlier product version', 'Предыдущая версия продукта'],
      help: ['The product has changed since this draft was prepared. A new draft is needed.', 'После подготовки текста продукт изменился. Для отправки нужен новый черновик.'],
    },
    GROUP_TARGET_CHANGED: {
      title: ['Group changed', 'Группа изменилась'],
      help: ['The current group differs from the saved destination. A new draft is needed.', 'Текущая группа не совпадает с сохранённой. Для отправки нужен новый черновик.'],
    },
    WAITING_FOR_GROUP_ACCESS: {
      title: ['Waiting for group access check', 'Ожидает проверки доступа к группе'],
      help: ['Sending needs a fresh access check for this group and sender.', 'Нужна актуальная проверка доступа к этой группе для выбранного отправителя.'],
    },
  };
  // Telegram write access and the sender's assignment in Partizan are separate.
  // Only describe the assignment if the current account check still matches.
  const groupAssignments = {
    CHANNEL_COMMENTS_ONLY: {
      title: ['Channel comments only', 'Только комментарии в каналах'],
      help: ['Partizan can use this account only for comments on channel posts. Sending a standalone group message is unavailable.',
        'В Partizan этому аккаунту разрешены только комментарии к постам в каналах. Отправка отдельного сообщения в группу недоступна.'],
    },
    GROUP_FORMAT_NOT_ALLOWED: {
      title: ['Group messages unavailable', 'Сообщения в группы недоступны'],
      help: ['The current Partizan settings for this account exclude standalone messages to groups.',
        'В настройках Partizan для этого аккаунта нет разрешения на отдельные сообщения в группы.'],
    },
    ASSIGNMENT_MISSING: {
      title: ['No active assignment', 'Нет действующего назначения'],
      help: ['This account has no active assignment to this project in Partizan.',
        'В Partizan этот аккаунт не назначен на текущий проект.'],
    },
    ASSIGNMENT_AMBIGUOUS: {
      title: ['Conflicting assignments', 'Назначения пересекаются'],
      help: ['Partizan found multiple assignments for this account and could not verify which one applies.',
        'Partizan нашёл несколько назначений аккаунта и не смог определить, какое из них действует.'],
    },
    ASSIGNMENT_INACTIVE: {
      title: ['Inactive assignment', 'Назначение не действует'],
      help: ['The assignment for this account is currently inactive. A new group access check will not reactivate it.',
        'Назначение аккаунта сейчас не действует. Проверка доступа к группе его не возобновит.'],
    },
    ASSIGNMENT_UNVERIFIED: {
      title: ['Assignment not verified', 'Назначение не подтверждено'],
      help: ['Partizan could not verify this account’s assignment for the group message.',
        'Partizan не смог подтвердить назначение аккаунта для этого сообщения в группу.'],
    },
    PLAN_SENDER_MISMATCH: {
      title: ['Different sender in plan', 'В плане другой отправитель'],
      help: ['The sender in the current plan differs from the account used to prepare this group message.',
        'В текущем плане указан другой отправитель. Этот текст подготовлен для исходного аккаунта.'],
    },
    PLAN_SENDER_MISSING: {
      title: ['No group sender in plan', 'В плане нет отправителя для группы'],
      help: ['The account assignment is valid, but the current plan has no sender for this group message.',
        'Назначение аккаунта действует, но в текущем плане для этого сообщения в группу не выбран отправитель.'],
    },
  };
  const replyAssignments = {
    CHANNEL_COMMENTS_ONLY: {
      title: groupAssignments.CHANNEL_COMMENTS_ONLY.title,
      help: ['This account can comment on channel posts. Partizan cannot send replies to group members from it.',
        'В Partizan этому аккаунту разрешены только комментарии к постам в каналах. Отправка ответов участникам группы недоступна.'],
    },
    GROUP_FORMAT_NOT_ALLOWED: {
      title: ['Group replies unavailable', 'Ответы в группах недоступны'],
      help: ['This account cannot send replies to group members in Partizan.',
        'В Partizan для этого аккаунта недоступна отправка ответов участникам группы.'],
    },
  };
  function reviewBlocker(code, reason, actionType) {
    if (actionType === 'REPLY' && code === 'GROUP_TARGET_CHANGED') {
      return {
        title: ['Reply destination changed', 'Группа или сообщение изменились'],
        help: ['The current group or message differs from the one saved with this reply.',
          'Этот ответ подготовлен для другой группы или другого сообщения.'],
      };
    }
    if (code === 'GROUP_IDENTITY_REQUIRED' && actionType === 'REPLY' && Object.hasOwn(replyAssignments, reason)) {
      return replyAssignments[reason];
    }
    if (code === 'GROUP_IDENTITY_REQUIRED' && Object.hasOwn(groupAssignments, reason)) return groupAssignments[reason];
    return Object.hasOwn(reviewBlockers, code) ? reviewBlockers[code] : null;
  }
  const reviewAccount = action => {
    if (action.platform !== 'TELEGRAM' || !isPendingDraft(action) || isSavedOnlyDraft(action)) return action;
    const account = connectionState.get('TELEGRAM');
    const id = action.review_sender_account_id;
    let code = action.review_blocker_code;
    const groupDetails = code === 'GROUP_IDENTITY_REQUIRED' && (action.review_group_reason || action.review_preview_only);
    if (!reviewBlockers[code]?.account && ('review_sender_account_id' in action || groupDetails)) {
      if (id != null && account?.telegram_user_id != null && id !== account.telegram_user_id) code = 'TELEGRAM_ACCOUNT_CHANGED';
      else if ((action.review_publish_allowed || groupDetails) && (!Number.isSafeInteger(id) || id <= 0 || account?.telegram_user_id !== id
          || account.status !== 'ACTIVE' || selectedModeFor(action.platform) !== 'CLIENT_OWNED' || channelDetailsReadFailed)) {
        code = 'TELEGRAM_ACCOUNT_UNVERIFIED';
      }
    }
    const blocked = reviewBlockers[code]?.account;
    const notice = deliveryNotice(action);
    const label = blocked || id === null ? null : action.review_sender_label || account?.account_label
      || (account?.username ? '@' + account.username : account?.display_name);
    return {...action, review_sender_label:label, review_blocker_code:code,
      review_group_reason:code === 'GROUP_IDENTITY_REQUIRED' ? action.review_group_reason : null,
      review_preview_only:code === 'GROUP_IDENTITY_REQUIRED' && action.review_preview_only === true,
      review_access_status:blocked ? null : action.review_access_status,
      review_access_checked_at:blocked ? null : action.review_access_checked_at,
      review_publish_allowed:code || action.review_preview_only || notice?.uncertain
        || (notice && action.delivery_status !== 'NOT_SENT')
        ? false : action.review_publish_allowed};
  };
  const hasPreviousPlanBlocker = (action) =>
    /^This saved action belongs to a previous plan\./.test(action.review_publish_blocker ?? '');
  // Older payloads only identify a previous plan in the blocker text.
  const isArchivedDraft = action => action?.review_archived === true && action.action_status === 'SKIPPED';
  const isPreviousPlanDraft = (action) => {
    if (isArchivedDraft(action)) return true;
    if (!isPendingDraft(action)) return false;
    return action.saved_from_previous_plan ?? hasPreviousPlanBlocker(action);
  };
  const isSavedOnlyDraft = (action) => isPreviousPlanDraft(action)
    || (isPendingDraft(action) && action.review_queue_eligible === false);
  const canConfirmCommunityPublish = (action) => selectedModeFor(action?.platform) === 'CLIENT_OWNED'
    && !isSavedOnlyDraft(action)
    && !deliveryNotice(action)?.uncertain
    && (action?.platform === 'TELEGRAM'
      ? ['PREPARED', 'APPROVED'].includes(action.action_status) && action.review_publish_allowed === true
      : action?.action_status === 'APPROVED');
  const usesHistoryDraftPreview = (action) => isSavedOnlyDraft(action)
    || (action.platform === 'TELEGRAM' && action.action_status === 'APPROVED' && !canConfirmCommunityPublish(action))
    || (action.platform === 'TELEGRAM' && action.action_status === 'PREPARED'
      && action.review_publish_allowed === false && action.review_edit_allowed !== true);

  const communityActionButton = (action) => {
    const mode = selectedModeFor(action.platform);
    if (usesHistoryDraftPreview(action)) {
      return `<button class="button button-secondary" type="button" data-review-community-action="${escapeHtml(action.action_id)}">View draft</button>`;
    }
    if (action.action_status === 'PREPARED') {
      return `<button class="button button-secondary" type="button" data-review-community-action="${escapeHtml(action.action_id)}">${action.action_type === 'COMMENT' ? 'Review comment' : 'Review message'}</button>`;
    }
    if (action.action_status === 'APPROVED' && mode === 'CLIENT_OWNED') {
      return `<button class="button button-primary" type="button" data-review-community-action="${escapeHtml(action.action_id)}">Review & publish</button>`;
    }
    if (action.action_status === 'EXECUTED') {
      return `<button class="button button-secondary" type="button" data-review-community-action="${escapeHtml(action.action_id)}">View receipt</button><button class="button button-secondary" type="button" data-observe-community-action="${escapeHtml(action.action_id)}">Check observation</button>`;
    }
    if (action.action_status === 'APPROVED' && mode !== 'CLIENT_OWNED') {
      return `<button class="button button-secondary" type="button" data-focus-channel="${escapeHtml(action.platform)}">Choose execution mode</button>`;
    }
    return '';
  };

  const actionStatusLabel = (action) => {
    if (isArchivedDraft(action)) return tr('Archived draft', 'Архивный черновик');
    const delivery = deliveryNotice(action);
    if (delivery && action.action_status !== 'SKIPPED') return tr(...delivery.title);
    if (isPreviousPlanDraft(action)) return 'Saved draft · Previous plan';
    const blocker = reviewBlocker(action.review_blocker_code, action.review_group_reason, action.action_type);
    if (isPendingDraft(action) && blocker) return tr(...blocker.title);
    if (usesHistoryDraftPreview(action)) return 'Saved draft';
    return ({
      PREPARED: 'Draft ready', APPROVED: canConfirmCommunityPublish(action) ? 'Ready to publish' : 'Approved draft', EXECUTED: 'Published',
      FAILED: 'Needs attention', SKIPPED: 'Skipped', CANCELLED: 'Cancelled', REJECTED: 'Not approved',
    })[action.action_status] || 'Check status';
  };
  const actionTypeLabel = (action) => ({ COMMENT: 'Comment', REPLY: 'Reply', STANDALONE_POST: 'Group message' })[action.action_type] || 'Community action';
  const actionDate = (action) => {
    const raw = action.action_status === 'EXECUTED' ? action.execution_at : action.prepared_at;
    const date = raw ? new Date(raw) : null;
    return date && Number.isFinite(date.getTime()) ? date : null;
  };
  const dateGroup = (action) => actionDate(action)?.toLocaleDateString(tr('en-GB','ru-RU'), { day: 'numeric', month: 'long', year: 'numeric', timeZone:'UTC' }) || tr('Date not recorded','Дата неизвестна');
  const actionStamp = (action) => {
    const date = actionDate(action);
    if (!date) return tr('Date not recorded','Дата неизвестна');
    const label = action.action_status === 'EXECUTED' ? tr('Published','Опубликовано') : tr('Prepared','Подготовлено');
    return `${label} ${date.toLocaleString(tr('en-GB','ru-RU'), { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone:'UTC' })} UTC`;
  };
  const actionDestinationName = (action) => {
    const meaningful = title => typeof title === 'string' && title.trim() &&
      title.trim() !== action.target_url && title.trim().toLowerCase() !== `${String(action.platform).toLowerCase()} saved action`;
    const captured = [action.review_destination_title, action.opportunity_title].find(meaningful);
    if (captured) return captured;
    if (workspaceData?.projectId === currentProjectId() && action.action_id) {
      const periods = workspaceData.data?.performance?.periods || {};
      for (const period of ['30', '7']) {
        const record = periods[period]?.publications?.find(row =>
          String(row.action_id) === String(action.action_id) && row.platform === action.platform && meaningful(row.title));
        if (record) return record.title;
      }
    }
    const target = safeActionTarget(action);
    if (target && action.platform === 'TELEGRAM' && ['t.me', 'telegram.me'].includes(target.hostname.toLowerCase())) {
      const segments = target.pathname.split('/').filter(Boolean);
      const name = segments[0] === 's' ? segments[1] : segments[0];
      if (/^[a-zA-Z0-9_]{4,32}$/.test(name || '') && !['joinchat', 'share', 'proxy', 'addstickers'].includes(name.toLowerCase())) return '@' + name;
    }
    if (target && action.platform === 'REDDIT' && /(^|\.)reddit\.com$/i.test(target.hostname)) {
      const match = target.pathname.match(/^\/r\/([a-zA-Z0-9_]+)(?:\/|$)/);
      if (match) return 'r/' + match[1];
    }
    return action.platform === 'TELEGRAM' ? tr('Telegram group', 'Группа Telegram')
      : action.platform === 'REDDIT' ? tr('Reddit community', 'Сообщество Reddit') : action.platform;
  };
  const safeActionTarget = (action) => {
    try {
      const url = new URL(action.target_url);
      return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url : null;
    } catch (_) { return null; }
  };
  const actionTarget = (action) => {
    const url = safeActionTarget(action);
    return url ? `<a href="${escapeHtml(url.href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url.host + url.pathname + url.search)}</a>` : '';
  };

  const experimentFallbacks = new WeakMap();
  const syncCommunityExperimentRows = () => {
    if (communityActionsProjectId !== currentProjectId()) return;
    const byExperiment = new Map(communityActions.map(action => [String(action.experiment_id), action]));
    document.querySelectorAll('#current-work [data-experiment-id], #experiments [data-experiment-id]').forEach(row => {
      const action = byExperiment.get(row.dataset.experimentId);
      row.hidden = Boolean(action && row.parentElement.id === 'experiments');
      if (!action || row.hidden) {
        // A failed read or a removed action must not leave a stale review button.
        if (experimentFallbacks.has(row)) {
          row.replaceChildren(...experimentFallbacks.get(row));
          experimentFallbacks.delete(row);
        }
        return;
      }
      if (!experimentFallbacks.has(row)) experimentFallbacks.set(row, [...row.childNodes]);
      const reviewLabel = action.action_status === 'EXECUTED' ? 'View publication' : usesHistoryDraftPreview(action) ? 'View draft' : 'View action';
      row.innerHTML = `<strong data-i18n-ignore>${escapeHtml(actionDestinationName(action))}</strong><span>${escapeHtml(actionTypeLabel(action))} · ${escapeHtml(actionStatusLabel(action))}</span><div class="community-progress-target">${actionTarget(action) || 'Target not recorded'}</div><p class="community-action-copy">${escapeHtml(action.content_text || 'No saved text')}</p><small>${escapeHtml(actionStamp(action))}</small><div class="community-progress-review"><button type="button" class="text-button" data-review-community-action="${escapeHtml(action.action_id)}">${reviewLabel} →</button></div>`;
    });
    const extras = $('other-experiments');
    if (extras) extras.hidden = ![...$('experiments').children].some(row => !row.hidden);
  };

  const renderCommunityActions = (actions, state='ready') => {
    if (communityActionsProjectId !== currentProjectId()) return;
    reconcileOpenReview(actions);
    const history = document.querySelector('.experiments-card');
    if (!history) return;
    let inbox = $('community-action-inbox');
    if (!inbox) {
      inbox = document.createElement('section');
      inbox.id = 'community-action-inbox';
      inbox.className = 'community-action-inbox';
      history.insertBefore(inbox, history.querySelector('.history-diagnostics'));
    }
    // Preserve expanded details across a refresh, keyed by action rather than position.
    const expanded = new Set([...inbox.querySelectorAll('details[open]')].map(node => node.dataset.actionDetails));
    if (!actions.length) {
      inbox.innerHTML = '<header><div><p>Drafts and published messages will appear here. Opening a draft never publishes it.</p></div></header><div class="community-action-empty">No saved community actions yet.</div>';
    } else {
      const ordered = [...actions].sort((a, b) => (actionDate(b)?.getTime() || 0) - (actionDate(a)?.getTime() || 0) || String(a.action_id).localeCompare(String(b.action_id)));
      const groups = new Map();
      ordered.forEach(action => { const key = dateGroup(action); if (!groups.has(key)) groups.set(key, []); groups.get(key).push(action); });
      inbox.innerHTML = '<header><div><p>Opening a draft never publishes it.</p></div></header><div class="community-action-list">' + [...groups].map(([day, items]) => `<section class="community-action-day"><h4>${escapeHtml(day)}</h4>${items.map(action => {
        const published = action.action_status === 'EXECUTED';
        const delivery = deliveryNotice(action);
        const checkedAt = moscowTime(action.delivery_checked_at || action.execution_at, tr('en-GB','ru-RU'));
        const notice = delivery ? '<p class="delivery-note">' + escapeHtml(tr(...delivery.help))
          + (checkedAt ? tr(' Checked · ', ' Проверено · ') + escapeHtml(checkedAt) : '') + '</p>' : '';
        const observations = delivery ? '' : published ? (action.observation_checked_at
          ? (action.replies == null ? '<p>Observation available.</p>' : `<p>${Number(action.replies || 0)} replies · ${Number(action.removals || 0) > 0 ? 'Removal reported' : 'Observation available'}</p>`)
          : '<p>Results are being collected.</p>') : ['PREPARED', 'APPROVED'].includes(action.action_status)
            ? '<p>This message has not been sent.</p>' : '<p>No confirmed publication is recorded.</p>';
        const stamp = escapeHtml(actionStamp(action));
        const rating = action.publication_rating_available === true
          ? `<button class="button button-secondary" type="button" data-rate-publication="${escapeHtml(action.action_id)}" data-rating-project="${escapeHtml(communityActionsProjectId)}">Rate publication</button>` : '';
        const button = communityActionButton(action) + rating;
        const details = usesHistoryDraftPreview(action)
          ? `<div class="community-action-details"><div class="community-action-actions"><small>${stamp}</small>${button}</div></div>`
          : `<details class="community-action-details" data-action-details="${escapeHtml(action.action_id)}"${expanded.has(String(action.action_id)) ? ' open' : ''}><summary><span>${stamp}</span><span>${published ? tr('View publication','Посмотреть публикацию') : tr('View draft','Посмотреть черновик')}</span></summary><div class="community-action-expanded"><pre>${escapeHtml(action.content_text || 'No saved text')}</pre><p>${tr('Account mode','Режим работы')} · <span data-ui-publisher-mode>${escapeHtml(publisherModeLabel(action.publisher_mode))}</span></p>${observations}<div class="community-action-actions">${button || '<span>Review this action in activity details.</span>'}</div></div></details>`;
        return `<article class="community-action-card" data-action-id="${escapeHtml(action.action_id)}" data-display-at="${escapeHtml(actionDate(action)?.toISOString() || '')}" data-prepared-at="${escapeHtml(action.prepared_at || '')}" data-platform="${escapeHtml(action.platform)}" data-action-status="${escapeHtml(action.action_status)}" data-executed-at="${escapeHtml(action.execution_at || '')}" data-action-type="${escapeHtml(action.action_type)}"><div class="community-action-heading"><strong data-i18n-ignore>${escapeHtml(actionDestinationName(action))}</strong><span class="community-action-status${published ? ' is-published' : ''}">${escapeHtml(actionStatusLabel(action))}</span></div><div class="community-action-context">${escapeHtml(action.platform === 'TELEGRAM' ? 'Telegram' : action.platform === 'REDDIT' ? 'Reddit' : action.platform)} · <span>${escapeHtml(actionTypeLabel(action))}</span> · ${actionTarget(action) || 'Target not recorded'}</div><p class="community-action-copy">${escapeHtml(action.content_text || 'No saved text')}</p>${notice}${details}</article>`;
      }).join('')}</section>`).join('') + '</div>';
    }
    syncCommunityExperimentRows();
    communityReadState = state;
    window.dispatchEvent(new CustomEvent('partizan:community-actions-rendered', {detail:{projectId:communityActionsProjectId, state, actions, asOf:communityAsOf}}));
  };

  window.addEventListener('partizan:workspace-ready', () => {
    if (communityActionsProjectId !== currentProjectId()) return;
    syncCommunityExperimentRows();
  });

  document.addEventListener('click', event => {
    if (event.target.closest('[data-task-retry-drafts]')) refreshCommunityActions();
  });

  const scheduleReviewRead = () => {
    const id = currentProjectId();
    if (!id || id !== communityActionsProjectId || communityPublishInFlight || workspace.classList.contains('hidden')) return;
    window.clearTimeout(reviewReadTimer);
    reviewReadTimer = window.setTimeout(() => {
      if (id === currentProjectId() && id === communityActionsProjectId && !communityPublishInFlight) refreshCommunityActions();
    }, 0);
  };
  // Share the discovery poll. A draft can arrive after its search has completed,
  // even if the search itself and the most recent decision have not changed.
  window.addEventListener('partizan:telegram-search-rendered', event => {
    const signal = event.detail;
    if (!signal?.projectId || signal.projectId !== currentProjectId()) return;
    const signature = JSON.stringify(signal);
    if (signature !== lastSearchSignal || (!signal.asOf && Date.now() - lastReviewRead > 45000)) scheduleReviewRead();
    lastSearchSignal = signature;
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) scheduleReviewRead(); });

  const refreshCommunityActions = async () => {
    const projectId = currentProjectId();
    if (!projectId || awaitingProjectSnapshot) return;
    window.clearTimeout(reviewReadTimer);
    lastReviewRead = Date.now();
    const generation = ++communityReadGeneration;
    if (communityActionsProjectId !== projectId) {
      communityActionsProjectId = projectId;
      communityAsOf = null;
      communityActions = [];
      closeCommunityActionModal();
      renderCommunityActions([], 'loading');
    }
    try {
      let asOf = null;
      const actions = await api(`/customer/workspace/${encodeURIComponent(projectId)}/community-actions`, {},
        response => { asOf = response.headers?.get?.('date') || null; });
      if (generation !== communityReadGeneration || currentProjectId() !== projectId) return;
      communityAsOf = asOf;
      communityActions = actions.map(reviewAccount);
      renderCommunityActions(communityActions);
    } catch (error) {
      if (generation !== communityReadGeneration || currentProjectId() !== projectId) return;
      communityActions = [];
      communityAsOf = null;
      renderCommunityActions([], 'unavailable');
      showNotice(error.message, true);
    }
  };

  const ensureCommunityActionModal = () => {
    let modal = $('community-action-modal');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'community-action-modal';
    modal.className = 'community-action-modal hidden';
    modal.innerHTML = '<div class="community-action-dialog" role="dialog" aria-modal="true" aria-labelledby="community-action-title"><header><div><span id="community-action-review-label" class="eyebrow">Telegram comment</span><h3 id="community-action-title">Review comment</h3></div><button id="community-action-close" class="community-action-close" type="button" data-close-community-action aria-label="Close comment review">×</button></header><div id="community-action-review" class="community-action-review"></div><p id="community-action-policy-note"></p><p id="community-action-result" role="status" aria-live="polite"></p><label id="community-action-confirm-label" class="community-action-confirm"><input id="community-action-confirm" type="checkbox"> <span>I confirm sending this exact comment from my connected account.</span></label><div class="community-action-modal-actions"><button id="community-action-done" class="button button-secondary" type="button" data-close-community-action hidden>Done</button><button id="community-action-setup" class="button button-secondary" type="button" data-focus-channel="TELEGRAM" hidden>Telegram settings</button><button id="community-action-save" class="button button-secondary" type="button" hidden>Save draft</button><button id="community-action-skip" class="text-button" type="button" hidden>Skip this opportunity</button><button id="community-action-publish" class="button button-primary" type="button" disabled>Publish comment</button></div></div>';
    document.body.append(modal);
    const latestChecks = document.createElement('button');
    latestChecks.id = 'community-action-checks';
    latestChecks.className = 'button button-secondary';
    latestChecks.type = 'button';
    latestChecks.dataset.taskSearchDetails = '';
    latestChecks.hidden = true;
    latestChecks.addEventListener('click', closeCommunityActionModal);
    $('community-action-setup').before(latestChecks);
    modal.addEventListener('click', (event) => {
      if (event.target === modal || event.target.closest('[data-close-community-action]')) closeCommunityActionModal();
    });
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') { event.preventDefault(); closeCommunityActionModal(); }
      if (event.key !== 'Tab') return;
      const controls = [...modal.querySelectorAll('button:not([hidden]):not(:disabled), a[href], input:not(:disabled), textarea:not(:disabled)')].filter((node) => !node.closest('[hidden]'));
      const first = controls[0], last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    });
    $('community-action-confirm').addEventListener('change', (event) => {
      $('community-action-publish').disabled = communityPublishInFlight || !canConfirmCommunityPublish(selectedCommunityAction) || !event.target.checked || draftTextChanged();
    });
    $('community-action-publish').addEventListener('click', publishSelectedCommunityAction);
    $('community-action-save').addEventListener('click', () => updateReviewedDraft(false));
    $('community-action-skip').addEventListener('click', () => updateReviewedDraft(true));
    return modal;
  };

  const closeCommunityActionModal = () => {
    if (communityPublishInFlight) return;
    const modal = $('community-action-modal');
    if (modal) modal.classList.add('hidden');
    selectedCommunityAction = null;
    selectedReviewAccountId = null;
    if (communityReviewOpener?.isConnected) communityReviewOpener.focus();
  };

  const reviewSnapshot = action => JSON.stringify([
    action.action_id, action.action_status, action.platform, action.action_type,
    action.target_url, action.content_text, action.context_text, action.review_sender_label, action.review_destination_title,
    action.review_sender_account_id, action.review_blocker_code, action.review_publish_allowed,
    action.review_group_reason, action.review_preview_only, action.review_archived, action.review_restored,
    action.review_edit_allowed, action.review_queue_eligible, action.saved_from_previous_plan,
    action.last_group_publication_at, action.delivery_status, action.delivery_retry_at,
    action.delivery_stars, action.execution_outcome, action.review_close_allowed,
  ]);
  const reconcileOpenReview = actions => {
    const previous = selectedCommunityAction;
    if (!isPendingDraft(previous) || communityPublishInFlight || $('community-action-done')?.hidden === false) return;
    const latest = actions.find(action => action.action_id === previous.action_id);
    const account = connectionState.get(previous.platform)?.telegram_user_id ?? null;
    if (latest && account === selectedReviewAccountId && reviewSnapshot(latest) === reviewSnapshot(previous)
        && canConfirmCommunityPublish(latest) === !$('community-action-publish').hidden) return;
    // Never swap the text or carry an exact-text confirmation to another
    // revision. Keep any edits visible for copying until the user closes it.
    selectedCommunityAction = null;
    selectedReviewAccountId = null;
    const editor = $('community-action-edit');
    if (editor) editor.readOnly = true;
    $('community-action-confirm').checked = false;
    $('community-action-confirm').disabled = true;
    $('community-action-sender')?.remove();
    $('community-action-access')?.remove();
    if (previous.review_group_reason || previous.review_preview_only) {
      $('community-action-review-label').textContent = 'Telegram';
      $('community-action-title').textContent = tr('Reopen this draft', 'Откройте черновик снова');
    }
    for (const id of ['confirm-label','publish','save','skip','setup','checks']) $('community-action-' + id).hidden = true;
    $('community-action-publish').disabled = true;
    $('community-action-policy-note').textContent = tr(
      'This draft changed or could not be verified. Copy any edits and reopen the draft to see its current status.',
      'Черновик изменился или его не удалось проверить. Скопируйте свои правки и откройте черновик снова.',
    );
    if ($('community-action-edit-tip')) $('community-action-edit-tip').textContent = '';
  };
  const fitDraftText = editor => {
    if (!editor) return;
    editor.style.height = 'auto';
    editor.style.height = (editor.scrollHeight + editor.offsetHeight - editor.clientHeight) + 'px';
  };
  window.addEventListener('resize', () => {
    if (selectedCommunityAction) fitDraftText($('community-action-edit'));
  });

  const openCommunityActionModal = (action) => {
    if (communityPublishInFlight || communityActionsProjectId !== currentProjectId()) return;
    communityReviewOpener = document.activeElement;
    selectedCommunityAction = action;
    selectedReviewAccountId = connectionState.get(action.platform)?.telegram_user_id ?? null;
    const modal = ensureCommunityActionModal();
    const canPublish = canConfirmCommunityPublish(action);
    const closeAllowed = canCloseApproval(action);
    const delivery = deliveryNotice(action);
    const savedOnly = isSavedOnlyDraft(action);
    const previousPlan = isPreviousPlanDraft(action);
    $('community-action-review-label').textContent = `${action.platform === 'TELEGRAM' ? 'Telegram' : action.platform} · ${savedOnly ? actionStatusLabel(action) : publisherModeLabel(selectedModeFor(action.platform))}`;
    $('community-action-done').hidden = true;
    $('community-action-close').hidden = false;
    $('community-action-policy-note').hidden = false;
    const standalone = action.action_type === 'STANDALONE_POST';
    const comment = action.action_type === 'COMMENT';
    const groupReply = action.platform === 'TELEGRAM' && action.action_type === 'REPLY' && action.review_only;
    $('community-action-title').textContent = savedOnly ? 'View draft' : action.review_preview_only
      ? groupReply ? tr('Group reply preview', 'Предпросмотр ответа в группе')
        : tr('Group message preview', 'Предпросмотр сообщения в группу') : comment ? 'Review comment' : 'Review message';
    const targetUrl = safeActionTarget(action);
    const group = groupLabel(action, actionDestinationName(action));
    const target = targetUrl
      ? `<a href="${escapeHtml(targetUrl.href)}" target="_blank" rel="noopener noreferrer">${standalone
        && action.platform === 'TELEGRAM' ? tr('Open group in Telegram ↗', 'Открыть группу в Telegram ↗')
        : groupReply ? tr('Open original message in Telegram ↗', 'Открыть исходное сообщение в Telegram ↗')
          : escapeHtml(targetUrl.href)}</a>`
      : '<em>No target URL stored</em>';
    const blocker = delivery || reviewBlocker(action.review_blocker_code, action.review_group_reason, action.action_type);
    const waitingForAccess = !delivery && (action.review_blocker_code === 'WAITING_FOR_GROUP_ACCESS'
      || (action.action_type === 'STANDALONE_POST' && action.review_only === true && !canPublish
        && !action.review_blocker_code && !action.review_publish_blocker));
    if (!savedOnly && !canPublish && (blocker || waitingForAccess)) {
      $('community-action-review-label').textContent = 'Telegram · ' + tr(...(blocker || reviewBlockers.WAITING_FOR_GROUP_ACCESS).title);
    }
    const account = blocker?.account ? null : action.review_sender_label;
    const editable = !savedOnly && !closeAllowed && !delivery?.uncertain && action.review_edit_allowed === true;
    const source = standalone ? '<p>Standalone message to the whole group. It is not a reply to a post.</p>' +
      (action.context_text ? `<details><summary>${tr('Saved group context', 'Сохранённый контекст группы')}</summary><pre>${escapeHtml(action.context_text)}</pre></details>` : '')
      : action.context_text ? `<pre>${escapeHtml(action.context_text)}</pre>` : '<p>No source text was saved. Open the destination to check the context.</p>';
    const sendingAs = canPublish || (account && !savedOnly) ? `<p id="community-action-sender">${canPublish ? tr('Sending as:', 'Отправитель:') : tr('Draft account:', 'Аккаунт для черновика:')} <strong ${account ? 'data-i18n-ignore' : 'data-ui-publisher-mode'}>${escapeHtml(account || publisherModeLabel(selectedModeFor(action.platform)))}</strong></p>` : '';
    const checkedAt = action.review_access_checked_at ? new Date(action.review_access_checked_at) : null;
    const checkLabel = action.review_access_status === 'READY' && !delivery
      ? tr('Writing allowed at last check:', 'Право писать подтверждено при проверке:')
      : tr('Last recorded access check:', 'Последняя сохранённая проверка доступа:');
    const checked = checkedAt && Number.isFinite(checkedAt.getTime()) ? `<p id="community-action-access">${checkLabel} <time datetime="${escapeHtml(checkedAt.toISOString())}">${escapeHtml(checkedAt.toLocaleString(tr('en-GB', 'ru-RU'), {
      day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Moscow',
    }))} ${tr('MSK', 'МСК')}</time></p>` : action.review_blocker_code === 'WAITING_FOR_GROUP_ACCESS'
      ? `<p>${tr('No access check recorded for this group and account.', 'Для этой группы и аккаунта проверка доступа не зафиксирована.')}</p>` : '';
    $('community-action-review').innerHTML = `<div class="community-action-destination"><span>${standalone?'Group destination':'Saved discussion context'}</span><strong data-i18n-ignore>${escapeHtml(actionDestinationName(action))}</strong><code>${group ? escapeHtml(group) + " · " : ""}${target}</code>${source}${sendingAs}${checked}</div><div class="community-action-message"><span>${comment?'Your comment':'Your message'}</span>${editable ? `<textarea id="community-action-edit" maxlength="4000" rows="5" aria-label="Message text">${escapeHtml(action.content_text || '')}</textarea><small id="community-action-edit-tip"></small>` : `<pre>${escapeHtml(action.content_text || 'No content text stored')}</pre>`}</div>`;
    $('community-action-confirm-label').querySelector('span').textContent = `I confirm sending this exact ${comment?'comment':'message'} from ${account || 'my connected account'}.`;
    $('community-action-result').textContent = '';
    $('community-action-result').classList.remove('community-action-success');
    const savedPolicy = isArchivedDraft(action)
      ? tr('The conversation changed. This draft is saved for reference only.',
        'Обсуждение изменилось. Черновик сохранён в архиве только для чтения.')
      : previousPlan
      ? (hasPreviousPlanBlocker(action) ? action.review_publish_blocker : 'This saved action belongs to a previous plan. Its text is available for review; prepare a new message for the current opportunity before sending.')
      : /^This action needs the separate execution-request review\./.test(action.review_publish_blocker ?? '')
        ? action.review_publish_blocker : 'This saved draft cannot be sent from Activity.';
    const blockedPolicy = blocker ? tr(...blocker.help)
      : action.review_publish_blocker || 'Choose Use my account in channel settings to publish. Viewing this draft does not approve or send it.';
    $('community-action-policy-note').textContent = delivery && !canPublish
      ? tr(...delivery.help) + (previousPlan ? tr(' This draft belongs to a previous plan.', ' Это черновик из прошлого плана.') : '')
      : !canPublish
      ? (savedOnly ? savedPolicy : blockedPolicy)
      : action.platform === 'TELEGRAM' && !comment && action.review_restored === true
      ? tr('This group draft was restored from a previous plan. Check the text and destination before confirming again.',
        'Текст для группы вернулся из прошлого плана. Проверьте сообщение и адресата перед повторным подтверждением.')
      : comment && action.review_restored === true
      ? tr('This comment was restored from a previous plan. Review the text and confirm it again before sending.',
        'Комментарий вернулся из прошлого плана. Проверьте текст и заново подтвердите отправку.')
      : action.platform === 'REDDIT'
      ? 'Reddit policy stays fail-closed. This confirmation does not resolve ambiguous or stale community policy; the backend will still block the publish if policy clearance is missing.'
      : 'Only this message will be sent. Automatic activity stays as configured, including any pause.';
    if (delivery && canPublish) $('community-action-policy-note').textContent =
      tr(...delivery.help) + ' ' + $('community-action-policy-note').textContent;
    if (closeAllowed) $('community-action-policy-note').textContent += tr(
      ' Closing keeps the text in history and sends nothing.',
      ' При закрытии текст останется в истории. Сообщение не отправится.');
    $('community-action-setup').hidden = canPublish || savedOnly || waitingForAccess || (blocker && !blocker.account) || action.platform !== 'TELEGRAM';
    const latestChecks = $('community-action-checks');
    latestChecks.hidden = savedOnly || !waitingForAccess || canPublish;
    latestChecks.disabled = false;
    latestChecks.textContent = tr('All Telegram checks →', 'Сводка проверок Telegram →');
    $('community-action-publish').textContent = comment ? 'Publish comment' : standalone ? 'Send to group' : 'Publish reply';
    $('community-action-confirm').checked = false;
    $('community-action-confirm').disabled = !canPublish;
    $('community-action-confirm-label').hidden = !canPublish;
    $('community-action-publish').hidden = !canPublish;
    $('community-action-publish').disabled = true;
    $('community-action-save').hidden = !editable;
    $('community-action-skip').hidden = !editable && !closeAllowed;
    $('community-action-skip').textContent = closeAllowed
      ? tr('Close without sending','Закрыть без отправки') : tr('Skip this opportunity','Пропустить возможность');
    $('community-action-save').disabled = true;
    $('community-action-skip').disabled = false;
    const editor = $('community-action-edit');
    if (editor) editor.addEventListener('input', () => {
      if (selectedCommunityAction !== action) return;
      fitDraftText(editor);
      $('community-action-confirm').checked = false;
      $('community-action-confirm').disabled = !canPublish || draftTextChanged();
      $('community-action-publish').disabled = true;
      $('community-action-save').disabled = !draftTextChanged() || !editor.value.trim();
      latestChecks.disabled = draftTextChanged();
      $('community-action-edit-tip').textContent = !draftTextChanged() ? '' : canPublish
        ? 'Save the new text before confirming publication.'
        : tr('Saving changes the draft only.', 'Изменится только текст черновика.');
    });
    modal.classList.remove('hidden');
    fitDraftText(editor);
    if (action.action_status === 'EXECUTED') {
      renderCommunityPublication({ outcome: action.execution_outcome || 'EXECUTED', executed_url: action.executed_url });
      $('community-action-done').focus();
    } else $('community-action-close').focus();
  };

  const renderCommunityPublication = (receipt) => {
    const button = $('community-action-publish');
    const result = $('community-action-result');
    const published = receipt?.outcome === 'EXECUTED';
    $('community-action-title').textContent = published ? (selectedCommunityAction?.action_type === 'COMMENT' ? 'Comment published' : 'Message published') : 'Check publication status';
    $('community-action-review-label').textContent = published ? 'Successfully sent' : 'Needs attention';
    $('community-action-policy-note').hidden = true;
    $('community-action-close').hidden = true;
    $('community-action-done').hidden = false;
    $('community-action-setup').hidden = true;
    $('community-action-checks').hidden = true;
    result.classList.toggle('community-action-success', published);
    if ($('community-action-edit')) $('community-action-edit').readOnly = true;
    $('community-action-access')?.remove();
    const delivery = deliveryNotice({
      platform:selectedCommunityAction?.platform, execution_outcome:receipt?.outcome,
      delivery_status:receipt?.metadata?.error_code, delivery_stars:receipt?.metadata?.required_stars,
    });
    result.textContent = published ? 'Publication confirmed. ' : delivery ? tr(...delivery.help)
      : tr('Publication was not confirmed. Check the destination before trying again.',
        'Публикация не подтверждена. Перед новой попыткой проверьте отправку.');
    if (receipt?.outcome === 'EXECUTED' && /^https:\/\/t\.me\//.test(receipt.executed_url || '')) {
      const link = document.createElement('a');
      link.href = receipt.executed_url; link.textContent = 'Open publication ↗';
      link.target = '_blank'; link.rel = 'noopener noreferrer'; result.append(link);
    }
    $('community-action-confirm').checked = false;
    $('community-action-confirm').disabled = true;
    $('community-action-confirm-label').hidden = true;
    button.disabled = true;
    button.hidden = true;
    $('community-action-save').hidden = true;
    $('community-action-skip').hidden = true;
    $('community-action-done').focus();
  };

  let selectedReviewAccountId = null;
  const draftTextChanged = () => {
    const editor = $('community-action-edit');
    return Boolean(editor && editor.value.trim() !== String(selectedCommunityAction?.content_text || '').trim());
  };
  async function updateReviewedDraft(skip) {
    const action = selectedCommunityAction, projectId = currentProjectId(), editor = $('community-action-edit');
    const closeApproval = skip && canCloseApproval(action);
    if (communityPublishInFlight || (!closeApproval && (!action?.review_edit_allowed || !editor))
      || !projectId || projectId !== communityActionsProjectId
      || (!skip && (!draftTextChanged() || !editor.value.trim()))) return;
    communityPublishInFlight = true;
    if (editor) editor.disabled = true;
    for (const id of ['save', 'skip', 'publish', 'confirm']) $('community-action-' + id).disabled = true;
    try {
      await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/actions/${encodeURIComponent(action.action_id)}/draft`, {
        method: 'PATCH',
        body: JSON.stringify({expected_target_url: action.target_url, expected_content_text: action.content_text ?? '',
          edited_text: skip ? null : editor.value.trim(), ...(closeApproval ? {close_without_sending:true} : {})}),
      });
      if (projectId !== currentProjectId() || selectedCommunityAction !== action) return;
      window.dispatchEvent(new CustomEvent('partizan:telegram-draft-updated', {detail:{projectId}}));
      await refreshCommunityActions();
      if (projectId !== currentProjectId() || selectedCommunityAction !== action) return;
      communityPublishInFlight = false;
      closeCommunityActionModal();
      showNotice(closeApproval ? tr('Closed without sending. The text is in history.', 'Закрыто без отправки. Текст остался в истории.')
        : skip ? 'Opportunity skipped. The community remains eligible.' : 'Draft saved. Nothing was sent.');
    } catch (error) {
      if (projectId === currentProjectId() && selectedCommunityAction === action) {
        if (closeApproval) {
          $('community-action-result').textContent = tr('Closure unconfirmed. Reopen history to check the status.',
            'Закрытие не подтверждено. Проверьте статус в истории.');
          $('community-action-skip').hidden = true;
          selectedCommunityAction = null;
          await refreshCommunityActions();
          return;
        }
        $('community-action-result').textContent = error.message;
        editor.disabled = false;
        $('community-action-skip').disabled = false;
        editor.dispatchEvent(new Event('input'));
      }
    } finally { communityPublishInFlight = false; }
  }

  const reconcileDeliveryResult = (action, status) => {
    const current = communityActions.find(item => item.action_id === action.action_id);
    if (current?.action_status === 'EXECUTED' && current.execution_outcome === 'EXECUTED'
        && current.target_url === action.target_url && current.content_text === action.content_text) {
      renderCommunityPublication({outcome:'EXECUTED', executed_url:current.executed_url});
      return;
    }
    const delivery = deliveryNotice(current);
    if (delivery) $('community-action-result').textContent = tr(...delivery.help);
    else if (status) $('community-action-result').textContent += ' (' + status + ')';
  };
  async function publishSelectedCommunityAction() {
    const action = selectedCommunityAction;
    const projectId = currentProjectId();
    const button = $('community-action-publish');
    if (communityPublishInFlight || !action || !canConfirmCommunityPublish(action) || !projectId || projectId !== communityActionsProjectId
      || !button || button.hidden || !$('community-action-confirm').checked || draftTextChanged()) return;
    communityPublishInFlight = true;
    button.disabled = true;
    try {
      const platform = action.platform.toLowerCase();
      const body = action.platform === 'TELEGRAM'
        ? {
            confirm_publish: true,
            expected_target_url: action.target_url,
            expected_content_text: action.content_text,
            ...(selectedReviewAccountId != null ? {expected_telegram_user_id:selectedReviewAccountId} : {}),
            ...(action.action_status === 'PREPARED' ? { confirm_approval: true } : {}),
          }
        : {
            confirm_publish: true,
            confirm_policy_resolution: false,
          };
      const receipt = await api(`/customer/workspace/${encodeURIComponent(projectId)}/${platform}/actions/${encodeURIComponent(action.action_id)}/publish`, {
        method: 'POST',
        body: JSON.stringify(body),
      });
      if (projectId !== currentProjectId() || selectedCommunityAction !== action) return;
      renderCommunityPublication(receipt);
      await refreshCommunityActions();
      if (projectId !== currentProjectId() || selectedCommunityAction !== action) return;
      if (action.platform === 'TELEGRAM' && receipt?.outcome !== 'EXECUTED') reconcileDeliveryResult(action);
      notifyCommunityActionUpdated(projectId, action.action_id, 'publish');
    } catch (error) {
      if (projectId !== currentProjectId() || selectedCommunityAction !== action) return;
      // Approval can be saved before a send is refused. Re-read only, never
      // repeat the POST or carry the user's confirmation to a changed draft.
      if (action.platform !== 'TELEGRAM') {
        $('community-action-result').textContent = error.message;
        $('community-action-confirm').checked = false;
        return;
      }
      renderCommunityPublication(null);
      await refreshCommunityActions();
      if (projectId !== currentProjectId() || selectedCommunityAction !== action) return;
      reconcileDeliveryResult(action, error.status);
    } finally {
      communityPublishInFlight = false;
    }
  }

  const observeCommunityAction = async (actionId, button) => {
    const action = communityActions.find((item) => String(item.action_id) === String(actionId));
    const projectId = currentProjectId();
    if (!action || !projectId) return;
    button.disabled = true;
    try {
      const observation = await api(`/customer/workspace/${encodeURIComponent(projectId)}/${action.platform.toLowerCase()}/actions/${encodeURIComponent(action.action_id)}/observe`, { method: 'POST' });
      showNotice(`Observation checked: ${observation?.status || observation?.outcome || 'recorded'}.`);
      await refreshCommunityActions();
      notifyCommunityActionUpdated(projectId, action.action_id, 'observe');
    } catch (error) {
      showNotice(error.message, true);
      button.disabled = false;
    }
  };

  const dataObserver = new MutationObserver(() => {
    if (workspaceData?.projectId === currentProjectId() && workspaceData.data.channels_state === 'READY'
        && !workspace.dataset.channelsBootPending) render(latestChannels);
    else scheduleRefresh();
  });
  const connectDataObserver = () => {
    dataObserver.observe(snapshot, { childList: true });
    dataObserver.observe(tableBody, { childList: true });
  };

  const render = (channels) => {
    latestChannels = channels;
    dataObserver.disconnect();
    syncing = true;
    try {
      renderOverview(channels);
      renderDetails(channels);
      syncMetaSettingsControl(channels);
      polishDetailsCopy();
      if (communityActions.length && communityActionsProjectId === currentProjectId()) {
        communityActions = communityActions.map(reviewAccount);
        renderCommunityActions(communityActions);
      }
    } finally {
      syncing = false;
      connectDataObserver();
    }
    // Telegram has its own view with a back link at the top. Only the inline
    // controls of the other channels need to be scrolled into view.
    if (focusedPlatform && !['TELEGRAM', 'INSTAGRAM'].includes(focusedPlatform)) {
      const panel = tableBody.querySelector(`[data-execution-platform="${CSS.escape(focusedPlatform)}"] .channel-execution-panel`);
      if (panel) window.setTimeout(() => panel.scrollIntoView({ behavior: 'smooth', block: 'center' }), 50);
    }
  };

  const refresh = async () => {
    if (awaitingProjectSnapshot || syncing || workspace.classList.contains('hidden') || workspace.dataset.channelsBootPending) return;
    const projectId = currentProjectId();
    if (!projectId) return;
    const generation = ++channelReadGeneration;
    if (channelReadProject !== projectId) {
      channelReadProject = projectId;
      channelDetailsReadFailed = false;
      focusedPlatform = null; telegramModeDraft = null; telegramModeBase = null;
      telegramModeMessage = ''; telegramChallenge = null; telegramAutomation = null;
      latestChannels = []; tableBody.innerHTML = ''; applyManageView();
      connectionState.clear(); connectionReadErrors.clear();
    }
    try {
      const seed = workspaceData?.projectId === projectId && workspaceData.data.channels_state === 'READY'
        && Array.isArray(workspaceData.data.channels) && seededWorkspace !== workspaceData.data;
      const channels = seed ? workspaceData.data.channels : await api(`/customer/workspace/${encodeURIComponent(projectId)}/channels`);
      if (seed) seededWorkspace = workspaceData.data;
      const state = await fetchConnectionStates(channels || [], projectId);
      if (generation !== channelReadGeneration || projectId !== currentProjectId() || workspace.classList.contains('hidden')) return false;
      connectionState.clear(); state.connections.forEach((value, key) => connectionState.set(key, value));
      connectionReadErrors = state.errors; telegramAutomation = state.automation;
      automationReadFailed = state.automationError;
      channelDetailsReadFailed = false;
      render(channels || []);
      const account = connectionFor('TELEGRAM');
      channelLaunchSnapshot = {
        projectId, connectionStatus: account?.status || null,
        channel: latestChannels.find(channel => channel.platform === 'TELEGRAM') || null,
        username: account?.username || '', displayName: account?.display_name || '',
        automationStatus: telegramAutomation?.status || null,
        reviewPolicy: telegramAutomation?.review_policy || null,
        groupJoins: telegramAutomation?.allow_community_joins,
        dailyLimit: telegramAutomation?.max_publishes_per_day,
        accountUnavailable: connectionReadErrors.has('TELEGRAM'), automationUnavailable: automationReadFailed,
      };
      window.dispatchEvent(new CustomEvent('partizan:channel-launch-state', {detail:channelLaunchSnapshot}));
      await refreshCommunityActions();
      return true;
    } catch (error) {
      if (generation !== channelReadGeneration || projectId !== currentProjectId()) return false;
      channelLaunchSnapshot = {projectId, channelUnavailable:true, accountUnavailable:true, automationUnavailable:true};
      window.dispatchEvent(new CustomEvent('partizan:channel-launch-state', {detail:channelLaunchSnapshot}));
      showNotice(error.message, true);
      refreshCommunityActions();
      channelDetailsReadFailed = true;
      if (focusedPlatform === 'TELEGRAM') {
        telegramModeDraft = null; telegramModeBase = null; telegramModeMessage = '';
      }
      dataObserver.disconnect();
      try { renderDetails(latestChannels); } finally { connectDataObserver(); }
      return false;
    }
  };

  function scheduleRefresh() {
    window.clearTimeout(renderTimer);
    if (awaitingProjectSnapshot) return;
    renderTimer = window.setTimeout(() => refresh(), 0);
  }

  const updateChannel = async (platform, change) => {
    const projectId = currentProjectId();
    if (!projectId) return;
    await api(`/customer/workspace/${encodeURIComponent(projectId)}/channels`, {
      method: 'PUT',
      body: JSON.stringify({ channels: [{ platform, ...change }] }),
    });
  };

  const beginMetaConnect = async (button) => {
    const projectId = currentProjectId();
    if (!projectId) return;
    button.disabled = true;
    try {
      const payload = await api(`/customer/workspace/${encodeURIComponent(projectId)}/meta/connect`, { method: 'POST' });
      window.location.href = payload.authorization_url;
    } catch (error) {
      showNotice(error.message, true);
      button.disabled = false;
    }
  };

  const beginRedditConnect = async (button) => {
    const projectId = currentProjectId();
    if (!projectId) return;
    button.disabled = true;
    try {
      const payload = await api(`/customer/workspace/${encodeURIComponent(projectId)}/reddit/connect`, { method: 'POST' });
      window.location.href = payload.authorization_url;
    } catch (error) {
      showNotice(error.message, true);
      button.disabled = false;
    }
  };

  const scrollToChannelStart = () => {
    document.scrollingElement?.scrollTo({ top: 0, left: 0, behavior: 'instant' });
  };

  const focusChannel = async (platform, focus = null) => {
    if (telegramModeSaving) return;
    const projectId = currentProjectId();
    const tab = document.querySelector('[data-tab-panel="channels"]');
    document.querySelector('.tab-button[data-tab="channels"]')?.click();
    if (['TELEGRAM', 'INSTAGRAM'].includes(platform)) scrollToChannelStart();
    if (channelReadProject !== projectId) await refresh();
    if (projectId !== currentProjectId() || tab.classList.contains('hidden')) return;
    focusedPlatform = platform;
    telegramModeDraft = null; telegramModeBase = null; telegramModeMessage = '';
    if (latestChannels.length) render(latestChannels);
    if (['TELEGRAM', 'INSTAGRAM'].includes(platform)) scrollToChannelStart();
    await refresh();
    if (projectId !== currentProjectId() || tab.classList.contains('hidden') || focusedPlatform !== platform) return;
    if (platform === 'INSTAGRAM') {
      const placement = focus === 'placements' ? tableBody.querySelector('[data-execution-platform="INSTAGRAM"] [data-meta-placement]') : null;
      (placement || $('channel-manage-title') || tableBody.querySelector('[data-meta-manage-back]'))?.focus({preventScroll: !placement});
    }
    if (platform === 'TELEGRAM') {
      const disclosure = focus === 'permissions' ? tableBody.querySelector('.channel-manage-limits')
        : focus === 'account' ? tableBody.querySelector('.channel-manage-account details') : null;
      if (disclosure) {
        disclosure.open = true;
        disclosure.querySelector('summary')?.focus();
      } else if (focus === 'promotion') {
        const promotion = tableBody.querySelector('.channel-manage-promotion .channel-toggle');
        promotion?.closest('.channel-manage-promotion')?.scrollIntoView?.({block:'center'});
        (promotion || $('channel-manage-title'))?.focus({preventScroll:true});
      } else ($('channel-manage-title') || tableBody.querySelector('[data-telegram-manage-back]'))?.focus({ preventScroll: true });
    }
  };

  window.addEventListener('partizan:manage-channel', event => {
    const platform = event.detail?.platform;
    if (['INSTAGRAM', 'TELEGRAM'].includes(platform)) focusChannel(platform, event.detail?.focus);
  });

  const receiveWorkspace = event => {
    const { projectId, data } = event.detail || {};
    if (projectId === currentProjectId() && data?.project?.project_id === projectId) {
      awaitingProjectSnapshot = false;
      workspaceData = { projectId, data };
      if (data.channels_state && data.channels_state !== 'READY') {
        ++channelReadGeneration;
        channelDetailsReadFailed = true;
        latestChannels = []; overviewSignature = null;
        if (data.channels_state === 'UNAVAILABLE') {
          focusedPlatform = null; telegramModeDraft = null; telegramModeBase = null;
          tableBody.replaceChildren(); applyManageView();
        } else {
          tableBody.innerHTML = focusedPlatform
            ? '<tr><td colspan="7"><p role="status">Reading channel controls…</p></td></tr>' : '';
        }
        return;
      }
      if (['INSTAGRAM', 'TELEGRAM'].includes(focusedPlatform) && latestChannels.length) render(latestChannels);
      scheduleRefresh();
    }
  };
  window.addEventListener('partizan:languagechange', () => {
    if (communityActionsProjectId === currentProjectId() && communityActions.length) {
      renderCommunityActions(communityActions, communityReadState);
    }
    if (!latestChannels.length || channelReadProject !== currentProjectId()) return;
    dataObserver.disconnect();
    try {
      renderOverview(latestChannels);
      if (['INSTAGRAM', 'TELEGRAM'].includes(focusedPlatform)) renderDetails(latestChannels);
    } finally { connectDataObserver(); }
  });
  window.addEventListener('partizan:workspace-ready', receiveWorkspace);
  window.addEventListener('partizan:workspace-snapshot', receiveWorkspace);

  const platformFromOpportunity = (opportunity) => {
    if (!opportunity || opportunity.surface !== 'COMMUNITY') return null;
    const candidate = opportunity.url || (Array.isArray(opportunity.provenance) ? opportunity.provenance[0]?.url : null);
    if (!candidate) return null;
    try {
      const hostname = new URL(candidate, window.location.origin).hostname.toLowerCase();
      if (hostname === 't.me' || hostname === 'telegram.me') return 'TELEGRAM';
      if (hostname === 'reddit.com' || hostname.endsWith('.reddit.com')) return 'REDDIT';
    } catch (_) {
      return null;
    }
    return null;
  };

  const handleActivationOpportunity = async (event) => {
    const button = event.target.closest('#activation-primary');
    if (!button || !/^Open where to do this/.test((window.PartizanLocale?.originalText(button) ?? button.textContent) || '')) return;
    const projectId = currentProjectId();
    if (!projectId) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    button.disabled = true;
    try {
      const data = await api(`/customer/workspace/${encodeURIComponent(projectId)}`);
      const opportunity = data.preview_opportunity || null;
      const platform = platformFromOpportunity(opportunity);
      if (platform) {
        showNotice(`Choose how to execute this ${platform === 'TELEGRAM' ? 'Telegram' : 'Reddit'} opportunity. Connecting an account is optional until you choose client-owned execution.`);
        await focusChannel(platform);
        return;
      }
      const destination = opportunity?.url || (Array.isArray(opportunity?.provenance) ? opportunity.provenance[0]?.url : null);
      if (destination) window.open(destination, '_blank', 'noopener,noreferrer');
      else showNotice('This opportunity has no safe destination URL yet.', true);
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
    }
  };

  document.addEventListener('click', handleActivationOpportunity, true);

  snapshot.addEventListener('click', async (event) => {
    const focus = event.target.closest('[data-focus-channel]');
    if (focus) {
      await focusChannel(focus.dataset.focusChannel);
      return;
    }
    const button = event.target.closest('[data-channel-connect="INSTAGRAM"]');
    if (button) beginMetaConnect(button);
  });

  const changePromotionToggle = async (event) => {
    const toggle = event.target.closest('.channel-toggle');
    if (!toggle) return;
    const mode = toggle.checked ? toggle.dataset.onMode : 'OFF';
    const platform = toggle.dataset.platform;
    toggle.disabled = true;
    const label = toggle.closest('.channel-toggle-control')?.querySelector('.channel-toggle-label');
    if (label) label.textContent = toggle.checked ? tr('On', 'Вкл.') : tr('Off', 'Выкл.');
    try {
      await updateChannel(platform, { mode });
      showNotice(platform === 'INSTAGRAM' && mode === 'RESEARCH_ONLY'
        ? tr('Ad preview prepared.', 'Предпросмотр объявления подготовлен.') : tr(
          `${platform === 'INSTAGRAM' ? 'Instagram & Facebook' : platform} ${toggle.checked ? 'enabled' : 'turned off'}.`,
          `${platform === 'INSTAGRAM' ? 'Instagram и Facebook' : platform}: ${toggle.checked ? 'включено' : 'выключено'}.`));
      await refresh();
    } catch (error) {
      showNotice(error.message, true);
      await refresh();
    } finally {
      toggle.disabled = false;
    }
  };
  snapshot.addEventListener('change', changePromotionToggle);
  tableBody.addEventListener('change', changePromotionToggle);

  tableBody.addEventListener('change', async (event) => {
    const radio = event.target.closest('[name="telegram_mode"]');
    if (radio && !telegramModeSaving) {
      const channel = latestChannels.find(c => c.platform === 'TELEGRAM');
      if (!channel || channelReadProject !== currentProjectId()) return;
      telegramModeBase = telegramModeBase || channel.mode;
      telegramModeDraft = radio.value === channel.mode ? null : radio.value;
      if (!telegramModeDraft) telegramModeBase = null;
      telegramModeMessage = '';
      render(latestChannels);
      tableBody.querySelector(`[name="telegram_mode"][value="${CSS.escape(radio.value)}"]`)?.focus();
      return;
    }
    const select = event.target.closest('.channel-publisher-select, [data-meta-placement]');
    if (!select) return;
    const isPlacement = select.hasAttribute('data-meta-placement');
    const platform = isPlacement ? 'INSTAGRAM' : select.dataset.platform;
    const value = select.value;
    if (!value) return;
    select.disabled = true;
    focusedPlatform = platform;
    try {
      if (isPlacement) {
        await updateChannel(platform, { meta_placement: value });
        showNotice(tr('Ad placements saved.', 'Площадки размещения сохранены.'));
      } else {
        const publisher_mode = value;
        await updateChannel(platform, { publisher_mode });
        showNotice(`${platform}: ${publisherModeLabel(publisher_mode)} selected.`);
      }
      await refresh();
    } catch (error) {
      showNotice(error.message, true);
      await refresh();
    } finally {
      select.disabled = false;
    }
  });

  tableBody.addEventListener('submit', async (event) => {
    const modeForm = event.target.closest('[data-telegram-channel-mode]');
    if (modeForm) {
      event.preventDefault();
      const projectId = currentProjectId();
      const channel = latestChannels.find(c => c.platform === 'TELEGRAM');
      const epoch = projectEpoch;
      if (telegramModeSaving || channelReadProject !== projectId || !channel
          || telegramModeBase !== channel.mode || !['AUTO', 'RESEARCH_ONLY', 'OFF'].includes(telegramModeDraft)) return;
      const mode = telegramModeDraft;
      telegramModeSaving = true; telegramModeMessage = ''; render(latestChannels);
      try {
        await updateChannel('TELEGRAM', { mode });
        if (projectId !== currentProjectId() || epoch !== projectEpoch) return;
        telegramModeDraft = null; telegramModeBase = null;
        const refreshed = await refresh();
        const confirmed = channelReadProject === projectId && latestChannels.find(c => c.platform === 'TELEGRAM')?.mode === mode;
        telegramModeMessage = refreshed || confirmed ? 'Settings saved' : 'Saved, but current settings could not be read. Reopen Telegram to check.';
      } catch (error) {
        if (projectId === currentProjectId() && epoch === projectEpoch) telegramModeMessage = error.message;
      } finally {
        if (epoch !== projectEpoch) return;
        telegramModeSaving = false;
        if (projectId === currentProjectId() && tableBody.querySelector('[data-telegram-channel-mode]')) render(latestChannels);
      }
      return;
    }
    const startForm = event.target.closest('[data-telegram-start]');
    const confirmForm = event.target.closest('[data-telegram-confirm]');
    const automationForm = event.target.closest('[data-telegram-automation-enable]');
    if (!startForm && !confirmForm && !automationForm) return;
    event.preventDefault();
    const projectId = currentProjectId();
    if (!projectId) return;
    const submit = event.target.querySelector('button[type="submit"]');
    if (submit?.disabled || (automationForm && !automationForm.reportValidity())) return;
    if (submit) submit.disabled = true;
    try {
      if (automationForm) {
        const form = new FormData(automationForm);
        const maximum = Number(form.get('max_publishes_per_day') || 1);
        telegramAutomation = await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/automation`, {
          method: 'PUT',
          body: JSON.stringify({
            confirm_client_owned_execution: form.get('confirm_client_owned_execution') === 'on',
            allow_community_joins: form.get('allow_community_joins') === 'on',
            max_publishes_per_day: maximum,
          }),
        });
        const review = telegramAutomation.review_policy === 'AUTOMATIC'
          ? tr('Automatic sending allowed after checks.', 'После проверок разрешена автоотправка.')
          : tr('Each text needs your approval before sending.', 'До отправки нужно согласовать каждый текст.');
        const joins = telegramAutomation.allow_community_joins === true
          ? tr('Automatic joins allowed.', 'Автовступления разрешены.')
          : tr('Automatic joins off.', 'Автовступления выключены.');
        showNotice([tr('Telegram permissions saved.', 'Разрешения Telegram сохранены.'), review, joins].join(' '));
      } else if (startForm) {
        const phone = new FormData(startForm).get('phone_number');
        telegramChallenge = await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/connection/start`, {
          method: 'POST',
          body: JSON.stringify({ phone_number: String(phone || '').trim() }),
        });
        showNotice('Telegram sent a login code. Enter it here to finish the connection.');
      } else if (confirmForm && telegramChallenge) {
        const form = new FormData(confirmForm);
        const password = String(form.get('password') || '');
        const payload = await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/connection/confirm`, {
          method: 'POST',
          body: JSON.stringify({
            challenge_id: telegramChallenge.challenge_id,
            code: String(form.get('code') || '').trim(),
            ...(password ? { password } : {}),
          }),
        });
        if (payload.status === 'PASSWORD_REQUIRED') {
          telegramChallenge = payload;
          showNotice('Telegram requires your 2FA password to finish this login.');
        } else {
          telegramChallenge = null;
          connectionState.set('TELEGRAM', payload);
          showNotice('Telegram connected. No publish was triggered.');
        }
      }
      await refresh();
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      if (submit) submit.disabled = false;
    }
  });

  tableBody.addEventListener('click', async (event) => {
    const back = event.target.closest('[data-telegram-manage-back], [data-meta-manage-back]');
    if (back) {
      if (telegramModeSaving) return;
      const platform = back.hasAttribute('data-meta-manage-back') ? 'INSTAGRAM' : 'TELEGRAM';
      focusedPlatform = null; telegramModeDraft = null; telegramModeBase = null; telegramModeMessage = '';
      render(latestChannels);
      if ($('design-channel-details')) $('design-channel-details').open = false;
      scrollToChannelStart();
      document.querySelector(`[data-design-manage="${platform}"]`)?.focus({ preventScroll: true });
      return;
    }
    const connect = event.target.closest('[data-connect-channel]');
    if (connect) {
      if (connect.dataset.connectChannel === 'REDDIT') await beginRedditConnect(connect);
      if (connect.dataset.connectChannel === 'INSTAGRAM') await beginMetaConnect(connect);
      return;
    }

    const projectId = currentProjectId();
    if (!projectId) return;

    const disableJoins = event.target.closest('[data-telegram-joins-disable]');
    if (disableJoins) {
      if (disableJoins.disabled || projectId !== channelReadProject) return;
      disableJoins.disabled = true;
      const panel = disableJoins.closest('.telegram-automation-panel');
      const editor = panel.querySelector('form');
      editor.inert = true;
      try {
        const saved = await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/automation/joins`,
          {method: 'DELETE'});
        if (projectId !== currentProjectId()) return;
        if (saved?.allow_community_joins !== false) {
          throw new Error(tr('Check the current Telegram permissions.', 'Проверьте действующие разрешения Telegram.'));
        }
        telegramAutomation = saved;
        render(latestChannels);
        showNotice(tr('Automatic joins off. Other permissions have not changed.',
          'Автовступления выключены. Остальные разрешения не изменились.'));
        await refresh();
      } catch (error) {
        if (projectId === currentProjectId()) showNotice(error.message, true);
        disableJoins.disabled = false;
        editor.inert = false;
      }
      return;
    }

    const pauseAutomation = event.target.closest('[data-telegram-automation-pause]');
    if (pauseAutomation) {
      pauseAutomation.disabled = true;
      try {
        telegramAutomation = await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/automation/pause`, { method: 'POST' });
        showNotice('Telegram automation paused. No new automated Telegram publish can start.');
        await refresh();
      } catch (error) {
        showNotice(error.message, true);
        pauseAutomation.disabled = false;
      }
      return;
    }

    const revokeAutomation = event.target.closest('[data-telegram-automation-revoke]');
    if (revokeAutomation) {
      revokeAutomation.disabled = true;
      try {
        telegramAutomation = await api(`/customer/workspace/${encodeURIComponent(projectId)}/telegram/automation`, { method: 'DELETE' });
        showNotice('Telegram automation revoked. Re-enabling requires explicit authorization again.');
        await refresh();
      } catch (error) {
        showNotice(error.message, true);
        revokeAutomation.disabled = false;
      }
      return;
    }

    const disconnect = event.target.closest('[data-disconnect-channel]');
    if (!disconnect) return;
    const platform = disconnect.dataset.disconnectChannel;
    if (!['TELEGRAM', 'REDDIT'].includes(platform)) return;
    disconnect.disabled = true;
    try {
      await api(`/customer/workspace/${encodeURIComponent(projectId)}/${platform.toLowerCase()}/connection`, { method: 'DELETE' });
      if (platform === 'TELEGRAM') {
        telegramChallenge = null;
        telegramAutomation = null;
      }
      connectionState.delete(platform);
      showNotice(`${platform === 'TELEGRAM' ? 'Telegram' : 'Reddit'} disconnected.`);
      await refresh();
    } catch (error) {
      showNotice(error.message, true);
      disconnect.disabled = false;
    }
  });

  document.addEventListener('click', async (event) => {
    const review = event.target.closest('[data-review-community-action]');
    if (review) {
      const action = communityActions.find((item) => String(item.action_id) === String(review.dataset.reviewCommunityAction));
      if (action) openCommunityActionModal(action);
      return;
    }
    const observe = event.target.closest('[data-observe-community-action]');
    if (observe) {
      await observeCommunityAction(observe.dataset.observeCommunityAction, observe);
      return;
    }
    const focus = event.target.closest('#community-action-inbox [data-focus-channel], #community-action-modal [data-focus-channel]');
    if (focus) {
      closeCommunityActionModal();
      await focusChannel(focus.dataset.focusChannel);
    }
  });

  const handleRedditCallback = () => {
    const url = new URL(window.location.href);
    const state = url.searchParams.get('reddit');
    if (!state) return;
    if (state === 'connected') showNotice('Reddit connected. Publishing still requires an approved action, policy clearance and explicit confirmation.');
    if (state === 'error') showNotice(`Reddit connection failed${url.searchParams.get('reason') ? `: ${url.searchParams.get('reason')}` : '.'}`, true);
    url.searchParams.delete('reddit');
    url.searchParams.delete('reason');
    window.history.replaceState({}, '', `${url.pathname}?${url.searchParams.toString()}`.replace(/\?$/, ''));
    focusedPlatform = 'REDDIT';
    document.querySelector('.tab-button[data-tab="channels"]')?.click();
  };

  let workspaceWasVisible = !workspace.classList.contains('hidden');
  const workspaceObserver = new MutationObserver(() => {
    const visible = !workspace.classList.contains('hidden');
    if (visible && !workspaceWasVisible) scheduleRefresh();
    else if (!visible) clearChannelProject(false);
    workspaceWasVisible = visible;
  });
  const clearChannelProject = (requireSnapshot = true) => {
    // Clearing the old controls also fires dataObserver. Wait for the new
    // workspace's authoritative snapshot before looking up its queue.
    // Merely hiding and reopening the same workspace is also supported.
    if (requireSnapshot !== false) awaitingProjectSnapshot = true;
    window.clearTimeout(renderTimer);
    channelLaunchSnapshot = null; communityReadState = null;
    window.clearTimeout(reviewReadTimer);
    ++communityReadGeneration; communityActionsProjectId = null;
    communityActions = []; communityAsOf = null; lastSearchSignal = '';
    selectedCommunityAction = null; selectedReviewAccountId = null; communityReviewOpener = null;
    $('community-action-modal')?.remove();
    $('community-action-inbox')?.replaceChildren();
    $('current-work')?.replaceChildren();
    $('experiments')?.replaceChildren();
    ++projectEpoch;
    ++channelReadGeneration; channelReadProject = null; workspaceData = null;
    channelDetailsReadFailed = false;
    focusedPlatform = null; telegramModeDraft = null; telegramModeBase = null;
    telegramModeSaving = false;
    telegramModeMessage = ''; telegramChallenge = null; telegramAutomation = null;
    latestChannels = []; connectionState.clear(); connectionReadErrors.clear();
    overviewSignature = null; snapshot.innerHTML = '';
    tableBody.innerHTML = ''; applyManageView();
  };
  window.addEventListener('partizan:workspace-loading', event => {
    if (communityActionsProjectId && communityActionsProjectId !== event.detail?.projectId) clearChannelProject();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.accessLost && communityActionsProjectId === event.detail.projectId) clearChannelProject();
  });
  window.addEventListener('partizan:launch-state-request', event => {
    const id = event.detail?.projectId;
    if (!id || id !== currentProjectId() || workspace.classList.contains('hidden')) return;
    if (channelLaunchSnapshot?.projectId === id)
      window.dispatchEvent(new CustomEvent('partizan:channel-launch-state', {detail:channelLaunchSnapshot}));
    if (communityActionsProjectId === id && communityReadState)
      window.dispatchEvent(new CustomEvent('partizan:community-actions-rendered', {
        detail:{projectId:id, state:communityReadState, actions:communityActions, asOf:communityAsOf},
      }));
  });
  $('project-switcher')?.addEventListener('change', () => clearChannelProject(), true);
  workspaceObserver.observe(workspace, { attributes: true, attributeFilter: ['class'] });
  ensureStyles();
  connectDataObserver();
  polishDetailsCopy();
  handleRedditCallback();
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
  scheduleRefresh();
})();
