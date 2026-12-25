(() => {
  const STYLE_ID = 'partizan-live-opportunities-style';
  const PANEL_ID = 'live-opportunities-panel';
  const RESEARCH_PANEL_ID = 'research-communities-panel';
  const DISCOVERY_PANEL_ID = 'telegram-discovery-panel';
  const COMMUNITIES_PANEL_ID = 'telegram-communities-panel';
  let communitiesTab = 'saved';
  let loadGeneration = 0;
  let lastProjectId = null;
  let refreshTimer = null;
  let discoveryGeneration = 0;
  let activitySnapshot = null;
  let targetsSnapshot = null;
  let workspaceSnapshot = null;
  let discoveryReadState = null;
  let manualAttempt = null;
  let manualTimer = null;

  const escapeHtml = (value) => String(value == null ? '' : value).replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
  })[char]);
  const tr = (en, ru) => document.documentElement.lang === 'ru' ? ru : en;

  const serviceCopy = value => window.PartizanLocale?.copy(value) ?? value;

  const currentProjectId = () => {
    const fromUrl = new URLSearchParams(window.location.search).get('project');
    if (fromUrl) return fromUrl;
    const switcher = document.getElementById('project-switcher');
    return switcher && switcher.value ? switcher.value : null;
  };

  const ensureStyles = () => {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement('style');
    style.id = STYLE_ID;
    style.textContent = `
      .live-opportunities-panel{margin:0 0 18px;padding:18px;border:1px solid var(--line);border-radius:16px;background:rgba(255,255,255,.018)}
      .live-opportunities-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;margin-bottom:14px}
      .live-opportunities-head h2{margin:2px 0 5px;font-size:18px}.live-opportunities-head p{margin:0;color:var(--muted);font-size:11px;line-height:1.5}
      .live-opportunities-count{flex:0 0 auto;padding:5px 8px;border:1px solid var(--line);border-radius:999px;color:var(--soft);font-size:9px;font-weight:700}
      .live-opportunities-list{display:grid;gap:10px}.live-opportunity{padding:14px;border:1px solid var(--line);border-radius:13px;background:rgba(0,0,0,.12)}
      .live-opportunity-top{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}.live-opportunity-top strong{font-size:12px;line-height:1.4}.live-opportunity-badges{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:5px}
      .live-opportunity-badge{padding:3px 6px;border:1px solid var(--line);border-radius:999px;color:var(--muted);font-size:8px;font-weight:700;white-space:nowrap}.live-opportunity-badge.ready{color:var(--accent)}.live-opportunity-badge.warn{color:var(--warn)}
      .live-opportunity-meta{margin:7px 0 0;color:var(--muted);font-size:9px}.live-opportunity p{margin:9px 0 0;color:var(--soft);font-size:10px;line-height:1.55}.live-opportunity-action{margin-top:10px;padding-top:9px;border-top:1px solid var(--line)}.live-opportunity-action b{display:block;margin-bottom:3px;font-size:9px;color:var(--muted)}
      .live-opportunity-links{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}.live-opportunity-links a{font-size:10px;color:var(--accent);text-decoration:none}.live-opportunity details{margin-top:10px}.live-opportunity summary{cursor:pointer;color:var(--muted);font-size:9px}.live-opportunity pre{margin:7px 0 0;padding:10px;border:1px solid var(--line);border-radius:9px;background:rgba(0,0,0,.18);color:var(--soft);white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;font-size:10px;line-height:1.5}
      .live-opportunity-stale{opacity:.68}.live-opportunities-history{margin-top:12px}.live-opportunities-history summary{cursor:pointer;color:var(--muted);font-size:10px}.live-opportunities-empty{color:var(--muted);font-size:10px;line-height:1.55}.live-opportunities-error{color:var(--warn);font-size:10px;line-height:1.55}
      .tg-discovery-list{display:grid;gap:7px}.tg-discovery-row{padding:10px 12px;border:1px solid var(--line);border-radius:11px;background:rgba(0,0,0,.08)}
      .tg-discovery-row-head{display:flex;align-items:center;justify-content:space-between;gap:10px}.tg-discovery-row-head b{font-size:11px;font-weight:650}.tg-discovery-row-head span{font-size:9px;color:var(--muted);font-weight:600}
      .tg-discovery-row p{margin:5px 0 0;color:var(--soft);font-size:10px;line-height:1.5}.tg-discovery-row small{display:block;margin-top:5px;color:var(--muted);font-size:9px;overflow-wrap:anywhere}
      [data-searxng-plan] .tg-discovery-row-head{flex-wrap:wrap;gap:4px 12px}
      [data-searxng-summary] .results-performance-table thead th{overflow-wrap:anywhere;padding:6px 2px}
      [data-searxng-summary] .results-performance-table tbody :is(td,th){padding:7px 2px}
      [data-searxng-history]{min-width:0;overflow-wrap:anywhere;font-size:13px;line-height:1.5}
      [data-searxng-history] summary{cursor:pointer;color:var(--rd-green,var(--accent));padding:5px 0;font-weight:600}
      [data-searxng-history] details{margin-top:8px;padding-top:4px;border-top:1px solid var(--rd-line,var(--line))}
      [data-searxng-history] summary span{display:block;color:var(--rd-ink,var(--text));font-weight:400}
      [data-searxng-history] ul{padding:0;margin:8px 0 0;list-style:none}
      [data-searxng-history] li{padding:6px 0;border-top:1px solid var(--rd-line,var(--line))}
      [data-searxng-history] code{font-size:inherit;white-space:normal;color:var(--rd-ink,var(--text))}
      .tg-discovery-meta{margin:9px 0 0;color:var(--muted);font-size:10px;line-height:1.5}.tg-discovery-meta b{color:var(--soft);font-weight:650}
      .tg-discovery-row .tg-discovery-muted{color:var(--muted)}.tg-discovery-row .tg-discovery-warn{color:var(--warn)}
      .telegram-search-result{border-top:1px solid var(--rd-line,var(--line));margin-top:16px;padding-top:14px}
      .telegram-search-result-title{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 12px}
      .telegram-search-result-title h3{margin:0;font-size:15px;line-height:1.4;font-weight:650}
      .telegram-search-result-title span,.telegram-search-result p{font-size:13px;line-height:1.45;color:var(--muted)}
      .telegram-search-result p{margin:6px 0 0;overflow-wrap:anywhere}
      [data-target-selection] a{display:inline-block;line-height:1.9;color:var(--rd-green,var(--accent));text-decoration:underline;text-underline-offset:3px}
      .telegram-search-counts:not([hidden]){display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:12px 0 8px}
      .telegram-search-counts>div{border:1px solid var(--rd-line,var(--line));border-radius:8px;padding:8px 10px}
      .telegram-search-counts>div dt{font-size:12px;line-height:1.35;overflow-wrap:anywhere}
      .telegram-activity-card .telegram-search-counts>div dd{font-size:18px;font-weight:600;line-height:1.35;text-align:left;margin:1px 0 0}
      #discovery-activity-status [data-source-checks]{grid-column:1/-1;min-width:0;padding:12px 16px;border:var(--v5-card);border-radius:16px;background:white;overflow-wrap:anywhere}
      [data-source-checks] summary{padding:4px 0;color:var(--rd-green,var(--accent));cursor:pointer;font-weight:600;font-size:14px}
      [data-source-checks] [data-source-status]{font-weight:400;color:var(--rd-ink,var(--text))}
      [data-source-checks] p{margin:6px 0 0;font-size:13px;line-height:1.45;color:var(--rd-muted,var(--muted));white-space:pre-line}
      [data-source-checks] .source-check-head{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px}
      [data-source-checks] .source-check-head>p{flex:1 1 19rem}
      [data-source-checks] .source-check-list>div{min-width:0}
      [data-source-checks] [data-source-report]::first-line{font-weight:600;color:var(--rd-ink,var(--text))}
      [data-source-checks] [data-outcome="FAILED"]::first-line{color:#9d371a}
      [data-source-checks] [data-outcome="COMPLETED"]::first-line{color:var(--rd-green,var(--accent))}
      [data-source-checks] button{scroll-margin-block:86px}
      [data-source-checks] .source-check-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,max(13rem,30%)),1fr));gap:12px;margin:14px 0 4px}
      [data-source-checks] [data-request-source]{width:100%;min-height:44px;height:auto;line-height:1.35;padding:8px 12px;white-space:normal}
      #discovery-activity-status [data-request-source]:disabled{opacity:1;cursor:default;background:#f3f7f5;color:#466156}
      [data-source-checks] [data-source-reason]{color:var(--rd-ink,var(--text))}
      @media(max-width:580px){[data-source-checks] .source-check-head>div{width:100%}}
      @media(max-width:580px){.telegram-search-counts:not([hidden]){grid-template-columns:repeat(2,minmax(0,1fr))}}
            .research-community-note{margin-top:8px;padding:8px 10px;border:1px solid var(--line);border-radius:9px;color:var(--muted);font-size:9px;line-height:1.5}
      .research-score-row{display:flex;flex-wrap:wrap;gap:6px;margin-top:9px}.research-score{padding:4px 7px;border:1px solid var(--line);border-radius:9px;color:var(--soft);font-size:8px}.research-score b{color:var(--muted);font-weight:600}
      .research-audience-evidence{margin-top:9px;padding:9px 10px;border:1px solid var(--line);border-radius:10px;background:rgba(255,255,255,.012);color:var(--soft);font-size:9px;line-height:1.5}.research-audience-evidence b{color:var(--muted);font-weight:600}
      @media(max-width:700px){.live-opportunities-head,.live-opportunity-top{display:block}.live-opportunity-badges{justify-content:flex-start;margin-top:8px}}
    `;
    document.head.appendChild(style);
  };

  const activityPanel = () => document.querySelector('[data-tab-panel="activity"]');

  const ensurePanel = () => {
    let panel = document.getElementById(PANEL_ID);
    if (panel) return panel;
    const activity = activityPanel();
    if (!activity) return null;
    panel = document.createElement('section');
    panel.id = PANEL_ID;
    panel.className = 'live-opportunities-panel';
    panel.innerHTML = '<div class="live-opportunities-head"><div><h2 data-i18n="Сохранённые площадки">Saved targets</h2><p data-i18n="Здесь показаны сохранённые проверки площадок. Готовность сообщений видна в очереди согласования.">Saved checks for these targets. The Review queue shows which drafts are ready.</p></div><span class="live-opportunities-count">Loading…</span></div><div class="live-opportunities-list"><div class="live-opportunities-empty">Reading saved opportunities…</div></div>';
    activity.insertBefore(panel, activity.firstChild);
    return panel;
  };

  const ensureResearchPanel = () => {
    let panel = document.getElementById(RESEARCH_PANEL_ID);
    if (panel) return panel;
    const activity = activityPanel();
    if (!activity) return null;
    panel = document.createElement('section');
    panel.id = RESEARCH_PANEL_ID;
    panel.className = 'live-opportunities-panel';
    panel.innerHTML = '<div class="live-opportunities-head"><div><h2 data-i18n="Сообщества для исследования">Communities to watch</h2><p data-i18n="Партизан пока только изучает эти сообщества и ничего в них не публикует.">These are research leads, not publish targets.</p></div><span class="live-opportunities-count">Loading…</span></div><div class="live-opportunities-list"><div class="live-opportunities-empty">Checking research communities…</div></div>';
    const livePanel = ensurePanel();
    if (livePanel && livePanel.nextSibling) activity.insertBefore(panel, livePanel.nextSibling);
    else activity.appendChild(panel);
    return panel;
  };

  const ensureDiscoveryPanel = () => {
    let panel = document.getElementById(DISCOVERY_PANEL_ID);
    if (panel) return panel;
    const activity = activityPanel();
    if (!activity) return null;
    panel = document.createElement('section');
    panel.id = DISCOVERY_PANEL_ID;
    panel.className = 'live-opportunities-panel';
    panel.innerHTML = '<section class="telegram-activity-card" id="discovery-activity-status"></section><details class="discovery-source-details"><summary>Search source details</summary><div class="live-opportunities-head"><div><span class="eyebrow" data-ui-copy>Telegram discovery</span><h2 data-ui-copy>How Partizan is finding opportunities</h2><p data-i18n="Здесь видны проверки источников на момент поиска. Перед отправкой Партизан проверит доступ ещё раз.">Saved source checks. These details describe the recorded run, not current permission to publish.</p></div><span class="live-opportunities-count">Loading…</span></div><div class="tg-discovery-list live-opportunities-list"><div class="live-opportunities-empty">Reading the latest search checks…</div></div><p class="tg-discovery-meta"></p></details>';
    const livePanel = ensurePanel();
    if (livePanel) activity.insertBefore(panel, livePanel);
    else activity.insertBefore(panel, activity.firstChild);
    return panel;
  };

  const scheduleLabel = (value) => {
    if (!value) return '';
    const when = new Date(value);
    if (Number.isNaN(when.getTime())) return '';
    return when.toLocaleString(tr('en-GB','ru-RU'), { timeZone: 'Europe/Moscow', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
  };

  const statusTime = (value) => {
    const date = new Date(value);
    if (!value || Number.isNaN(date.getTime())) return '';
    const isRussian = document.documentElement.lang === 'ru';
    const stamp = date.toLocaleString(isRussian ? 'ru-RU' : 'en-GB', {
      timeZone: 'Europe/Moscow', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false,
    });
    return `${stamp} ${isRussian ? 'МСК' : 'MSK'}`;
  };

  const sourceNames = {
    POSTS: ['New posts', 'Новые посты'],
    LINKS: ['Links in communities', 'Ссылки внутри сообществ'],
    NATIVE: ['New Telegram communities', 'Новые сообщества в Telegram'],
    SIMILAR: ['Similar channels', 'Похожие каналы'],
    TGSTAT: ['TGStat', 'TGStat'],
    SEARXNG: ['SearXNG', 'SearXNG'],
    ALL: ['Run all', 'Запустить всё'],
  };

  const createSourceChecks = () => {
    const checks = document.createElement('details');
    checks.dataset.sourceChecks = '';
    checks.dataset.i18nIgnore = '';
    checks.hidden = true;
    const control = source => `<div>
      <button type="button" class="button ${source === 'ALL' ? 'button-primary' : 'button-secondary'}"
        data-request-source="${source}" aria-describedby="source-note source-reason-${source}" disabled></button>
      <p id="source-reason-${source}" data-source-reason hidden></p>
      ${source === 'ALL' ? '' : `<p data-source-report="${source}" hidden></p>`}
    </div>`;
    checks.innerHTML = `<summary><span data-source-title></span><span data-source-status role="status"></span></summary>
      <div class="source-check-head"><p id="source-note"></p>${control('ALL')}</div>
      <div class="source-check-list">${Object.keys(sourceNames).filter(source => source !== 'ALL').map(control).join('')}</div>`;
    for (const button of checks.querySelectorAll('button')) button.addEventListener('click', requestManualSearch);
    return checks;
  };

  const ensureStatusCard = (root, prefix) => {
    if (!root || root.dataset.activityInitialized) return;
    // Preserve the already-bound Pause/Resume elements moved here by the design adapter.
    const controls = root.querySelector('#growth-run-controls');
    if (controls) controls.remove();
    root.className = 'telegram-activity-card';
    root.dataset.activityInitialized = 'true';
    root.setAttribute('aria-labelledby', `${prefix}-title`);
    root.innerHTML = `<div class="telegram-activity-top"><span>PARTIZAN ACTIVITY · TELEGRAM</span><span class="telegram-activity-badge" data-activity-field="badge"></span></div><div class="telegram-activity-heading"><div aria-live="polite"><h2 id="${prefix}-title" data-activity-field="title">Reading activity status…</h2><p id="${prefix}-copy" data-activity-field="copy">The next search time has not been confirmed yet.</p></div><div class="telegram-activity-controls"><div data-native-controls></div><div data-activity-actions></div></div></div><dl class="telegram-activity-times"><div><dt>Last successful search</dt><dd data-activity-field="last">Not available</dd></div><div><dt data-activity-field="nextLabel">Next search</dt><dd data-activity-field="next">Not confirmed</dd></div><div><dt>Last publication</dt><dd data-activity-field="publication">Not available</dd></div></dl><details class="telegram-activity-details"><summary>Activity details</summary><dl><div><dt>Telegram</dt><dd data-activity-field="channel">Not available</dd></div><div><dt>Account connection</dt><dd data-activity-field="connection">Not available</dd></div><div><dt>Latest search attempt</dt><dd data-activity-field="attempt">Not available</dd></div><div><dt>Saved publication permission</dt><dd data-activity-field="permission">Not available</dd></div><div data-overdue-row hidden><dt>Previous planned time</dt><dd data-activity-field="overdue">Not available</dd></div></dl></details><p class="telegram-activity-zone">All times in Moscow · UTC+3</p>`;
    if (controls) {
      root.querySelector('[data-native-controls]').replaceWith(controls);
      const link = document.createElement('button');
      link.type = 'button'; link.className = 'ws-text-link task-search-details'; link.dataset.taskSearchDetails = '';
      link.textContent = 'View search details →';
      root.querySelector('[data-activity-actions]').after(link);
      const last = document.createElement('p');
      last.className = 'task-latest-search'; last.hidden = true;
      root.querySelector('[data-activity-field="copy"]').after(last);
    }
    if (prefix === 'discovery-run') {
      const schedule = document.createElement('div');
      schedule.className = 'activity-v5-schedule';
      const top = root.querySelector('.telegram-activity-top');
      top.firstElementChild.textContent = 'Telegram';
      schedule.append(top, root.querySelector('.telegram-activity-heading'));

      const manual = document.createElement('div');
      manual.dataset.manualSearch = '';
      manual.dataset.i18nIgnore = '';
      manual.hidden = true;
      manual.innerHTML = `<button type="button" class="button button-primary" data-request-search
        aria-describedby="manual-search-note" disabled></button>
        <p role="status" data-manual-status hidden></p><p id="manual-search-note"></p>`;
      manual.querySelector('button').addEventListener('click', requestManualSearch);
      schedule.append(manual);

      const result = document.createElement('section');
      result.className = 'telegram-search-result'; result.dataset.latestSearchResult = '';
      result.innerHTML = `<div class="telegram-search-result-title"><h3 data-latest-search-heading>Last completed search</h3><span data-latest-search-completed hidden></span></div>
        <dl class="telegram-search-counts" data-latest-search-counts hidden>
          <div><dt data-i18n="Проверок доступа">Access checks</dt><dd data-access-count="checked"></dd></div>
          <div><dt data-i18n="Право писать подтверждено">Write access confirmed</dt><dd data-access-count="ready"></dd></div>
          <div><dt data-i18n="Требуют вступления (из проверенных)">Join needed among checked targets</dt><dd data-access-count="join_required"></dd></div>
          <div><dt data-i18n="Нет подтверждения доступа">Not ready after access check</dt><dd data-access-count="excluded"></dd></div>
        </dl>
        <p data-latest-search-access-note hidden></p>
        <p data-latest-search-targets hidden></p>
        <details class="activity-v5-search-details" hidden>
          <summary data-i18n="Подробности поиска">Search details</summary>
          <div data-target-selection data-i18n-ignore hidden></div>
          <p data-latest-search-drafts hidden></p>
          <p data-latest-search-membership hidden></p>
          <p data-additional-community-search hidden></p>
        </details>`;

      const review = document.createElement('section');
      review.dataset.latestSearchReview = '';
      review.className = 'activity-v5-review';
      review.hidden = true;

      // Detailed timestamps, policy and recorded publishing checks remain
      // available in one disclosure. The top of the page shows each date once.
      const details = root.querySelector('.telegram-activity-details');
      const times = root.querySelector('.telegram-activity-times');
      times.querySelector('[data-activity-field="last"]').closest('div').hidden = true;
      times.querySelector('[data-activity-field="next"]').closest('div').hidden = true;
      const facts = details.querySelector('dl');
      facts.prepend(...times.children);
      times.remove();
      details.append(root.querySelector('.telegram-activity-zone'));
      const publishingDetails = document.createElement('div');
      publishingDetails.className = 'activity-v5-publishing-details';
      details.append(publishingDetails);

      const publication = document.createElement('div');
      publication.className = 'activity-v5-publication';
      publication.hidden = true;
      root.append(schedule, result, createSourceChecks(), review, publication, details);
    }
  };

  const isCount = value => Number.isSafeInteger(value) && value >= 0;
  const similarCheck = stage => {
    if (stage.stage !== 'native' || typeof stage.recommendation_requested !== 'boolean') return '';
    if (!stage.recommendation_requested) return tr('No recommendation request sent', 'Запрос рекомендаций не отправляли');
    const sent = tr('Recommendations requested', 'Рекомендации запрошены');
    return stage.status === 'STAGED_UNVERIFIED' && isCount(stage.candidate_count) && stage.candidate_count > 0
      ? sent + '. ' + tr('Channels queued for verification', 'Каналов в очереди на проверку') + ' · ' + stage.candidate_count : sent;
  };
  const searchLanguages = stage => {
    const parts = [];
    if (stage.search_query && ['ru', 'en'].includes(stage.query_language)) {
      parts.push(tr('Query language', 'Язык запроса') + ' · ' + stage.query_language.toUpperCase());
    }
    const counts = ['ru', 'en'].filter(lang => isCount(stage.language_coverage?.[lang]))
      .map(lang => lang.toUpperCase() + ' ' + stage.language_coverage[lang]);
    if (counts.length) {
      parts.push(tr('Saved communities by text language', 'Сохранённые сообщества по языку текста')
        + ' · ' + counts.join(' · ') + '. ' + tr(
          'This count includes only suitable communities checked in the previous 30 minutes. Posting access is checked separately.',
          'Учтены подходящие сообщества, проверенные за 30 минут до подсчёта. Право писать проверяется отдельно.'
        ));
    }
    return parts.join('. ');
  };
  const countText = (value, label) => `${value} ${label}${value === 1 ? '' : 's'}`;
  const accessCounts = access => access && ['checked', 'ready', 'join_required', 'excluded'].every(key => isCount(access[key]))
    && access.ready + access.join_required + access.excluded === access.checked ? access : null;
  const accessNote = access => {
    if (!access) return 'Write-access checks were not recorded for this search.';
    if (!access.checked) return 'This search did not check write access on any targets.';
    if (!access.excluded) return '';
    if (!['blocked', 'check_failed', 'other'].every(key => isCount(access[key]))
        || access.blocked + access.check_failed + access.other !== access.excluded) {
      return 'The saved record does not say why these targets were excluded.';
    }
    const ru = document.documentElement.lang === 'ru';
    const reasons = ru ? [
      access.blocked ? `Нет права отправки или обсуждения (${access.blocked})` : '',
      access.check_failed ? `Незавершённые проверки (${access.check_failed})` : '',
      access.other ? `Другие причины (${access.other})` : '',
    ] : [
      access.blocked ? `${access.blocked} without write access or an available discussion` : '',
      access.check_failed ? `${countText(access.check_failed, 'access check')} could not finish` : '',
      access.other ? `${access.other} other ${access.other === 1 ? 'exclusion' : 'exclusions'}` : '',
    ];
    return reasons.filter(Boolean).join(' · ') + '.';
  };

  const setText = (node, text) => { if ((window.PartizanLocale?.originalText(node) ?? node.textContent) !== text) node.textContent = text; };
  const setOptionalText = (node, text) => { node.hidden = !text; setText(node, text); };
  const targetModes = {
    CHANNEL_COMMENT: ['Channel comment', 'Комментарий к посту'],
    GROUP_REPLY: ['Group reply', 'Ответ в группе'],
    STANDALONE_POST: ['Group message', 'Сообщение в группу'],
  };
  const accessRestrictions = {
    JOIN_REQUIRED: ['Membership required', 'Нужно вступить'],
    NO_WRITE_ACCESS: ['No write access', 'Нет права писать'],
    NO_DISCUSSION: ['Discussion unavailable', 'Обсуждение недоступно'],
    PRECHECK_FAILED: ['Access check incomplete', 'Проверка доступа не завершена'],
  };
  const targetAccess = {
    ...accessRestrictions,
    READY: ['Write access confirmed', 'Право писать подтверждено'],
    NOT_CHECKED: ['Access not checked', 'Доступ не проверялся'],
  };
  const targetReasons = {
    ...accessRestrictions,
    ELIGIBLE: ['Eligible for a draft', 'Подходит для подготовки текста'],
    GROUP_DRAFT_AVAILABLE: ['Eligible for a preview draft only. Sending is unavailable.',
      'Можно подготовить черновик для просмотра. Отправка недоступна.'],
    GROUP_DRAFT_PENDING: ['This group already had a draft awaiting review.',
      'Для этой группы уже был черновик на рассмотрении.'],
    AUDIENCE_UNCONFIRMED: ['Audience match unconfirmed', 'Соответствие аудитории не подтверждено'],
    TARGET_UNVERIFIED: ['Destination unverified', 'Площадка или пост не подтверждены'],
    TARGET_LANGUAGE_MISMATCH: ['Language is unknown or outside the project’s selection',
      'Язык текста не определён или не входит в список языков проекта'],
    ACCESS_UNVERIFIED: ['Write access unverified', 'Право писать не подтверждено'],
    SENDER_UNAVAILABLE: ['No eligible sender for this format', 'Для этого формата нет подходящего отправителя'],
    POLICY_BLOCKED: ['Community rules check did not pass', 'Проверка правил сообщества не пройдена'],
    PLAN_BLOCKED: ['Blocked by the current plan', 'Не соответствует условиям плана'],
    ACTION_NOT_ALLOWED: ['Format outside project permissions', 'Формат не разрешён в проекте'],
    PENDING: ['An earlier action here was pending', 'На момент поиска здесь уже было незавершённое действие'],
    PROCESSED: ['Already processed for this sender', 'Для этого отправителя цель уже обработана'],
    NOT_IN_PLAN: ['Outside the final plan', 'Не вошло в итоговый план'],
  };
  const targetLabel = (labels, code, fallback) => typeof code === 'string' && Object.hasOwn(labels, code)
    ? tr(...labels[code]) : fallback;
  const accessFailures = {
    SESSION_UNAVAILABLE: ['Could not connect the sending account.', 'Не удалось подключить аккаунт отправителя.'],
    SESSION_NOT_AUTHORIZED: ['The sending account is signed out of Telegram.', 'Аккаунт отправителя не авторизован в Telegram.'],
    PUBLISHER_ACCOUNT_CHANGED: ['The sending account changed or did not match.', 'Аккаунт отправителя сменился или не совпал с выбранным.'],
    INVALID_TARGET: ['Could not verify the address or message format.', 'Не удалось подтвердить адрес или формат сообщения.'],
    INVALID_GROUP_MESSAGE_CONTEXT: ['Missing data to verify the message and its group.', 'Недостаточно данных для сверки сообщения и группы.'],
    TARGET_IS_NOT_GROUP: ['The address did not resolve to a group.', 'По этому адресу не удалось найти группу.'],
    TARGET_GROUP_CHANGED: ['The address now points to a different group.', 'По этому адресу теперь другая группа.'],
    TARGET_IS_OWN_MESSAGE: ['The selected message was written by the sending account.', 'Выбранное сообщение написал сам отправитель.'],
    TARGET_MESSAGE_CHANGED: ['The message text no longer matched the saved text.', 'Текст сообщения не совпал с сохранённым.'],
    TARGET_NOT_FOUND: ['Telegram did not return the selected message.', 'Telegram не вернул выбранное сообщение.'],
    TARGET_NO_LONGER_LATEST: ['A different message was latest at the time of the check.', 'На момент проверки последним было другое сообщение.'],
    COMMUNITY_UNAVAILABLE: ['The connected account could not open the community or its discussion.', 'Подключённый аккаунт не смог открыть сообщество или обсуждение.'],
    COMMUNITY_LOOKUP_FAILED: ['Could not find the community or discussion in Telegram.', 'Не удалось найти сообщество или обсуждение в Telegram.'],
    MESSAGE_LOOKUP_FAILED: ['Could not read the selected message.', 'Не удалось прочитать выбранное сообщение.'],
    DISCUSSION_ACCESS_FLAGS_UNKNOWN: ['Telegram did not confirm whether guests can comment.', 'Telegram не подтвердил, могут ли гости комментировать.'],
    DISCUSSION_LOOKUP_FAILED: ['Could not verify access to the linked discussion.', 'Не удалось проверить доступ к обсуждению канала.'],
    MEMBERSHIP_LOOKUP_FAILED: ['Could not verify group membership and permissions.', 'Не удалось проверить участие в группе и права в ней.'],
    MEMBERSHIP_RESTRICTED: ['Telegram reported restrictions on this account in the group.', 'Telegram сообщил об ограничениях аккаунта в группе.'],
    PUBLIC_GROUP_UNVERIFIED: ['Could not verify a public group address for joining.', 'Не удалось подтвердить публичный адрес группы для вступления.'],
    TELEGRAM_WAIT: ['Telegram requested a pause.', 'Telegram запросил паузу.'],
    TELEGRAM_TIMEOUT: ['Telegram did not respond in time.', 'Telegram не ответил вовремя.'],
    TELEGRAM_CONNECTION_FAILED: ['Could not connect to Telegram.', 'Не удалось подключиться к Telegram.'],
    PREFLIGHT_UNAVAILABLE: ['The access check was unavailable for this format.', 'Для этого формата проверка доступа была недоступна.'],
  };
  const accessFailureLabel = (code, localize = tr) => typeof code === 'string' && Object.hasOwn(accessFailures, code)
    ? localize(...accessFailures[code]) : '';
  const channelReasons = {
    ...accessFailures,
    ACCOUNT_UNVERIFIED: ['A saved restriction needs to be checked for the current account.', 'Нужно проверить, действует ли прежнее ограничение для этого аккаунта.'],
    ACCOUNT_RESTRICTED: ['Telegram restricted this account in the discussion.', 'Telegram ограничил этот аккаунт в обсуждении.'],
    NO_WRITE_ACCESS: ['The account lacks permission to write in the discussion.', 'У аккаунта нет права писать в обсуждении.'],
    JOIN_REQUIRED: ['The account needs to join the discussion before commenting.', 'Чтобы оставить комментарий, аккаунту нужно вступить в обсуждение.'],
    NO_DISCUSSION: ['At the last check the channel had no linked discussion.', 'При последней проверке у канала не было связанного обсуждения.'],
    POST_NO_DISCUSSION: ['No discussion was available for the checked post.', 'У проверенного поста нет доступной ветки комментариев.'],
    DISCUSSION_CHANGED: ['The post points to a different discussion than the channel.', 'У поста и канала разные группы обсуждения.'],
    ACCESS_EXPIRED: ['The previous access check has expired.', 'Истёк срок проверки прав отправителя.'],
    ACCESS_NOT_CHECKED: ['No verified access check for this account.', 'Для этого аккаунта нет подтверждённой проверки доступа.'],
    ACCESS_FAILED: ['The access check failed without a recorded cause.', 'Не удалось проверить доступ. Причина не сохранена.'],
    CHECKED_OTHER_POST: ['The access check covered a different post.', 'Доступ проверяли для другого поста.'],
    SOURCE_UNVERIFIED: ['No verified channel snapshot is available.', 'Нет подтверждённых данных о канале.'],
    SOURCE_EXPIRED: ['The channel needs a fresh check for recent posts.', 'Нужно заново проверить последние посты канала.'],
    NO_COMMENT_SURFACE: ['The channel check did not confirm that comments are available.', 'При проверке канала не удалось подтвердить доступность комментариев.'],
    NO_RECENT_POST: ['No recent post was found.', 'В канале не найдено свежих постов.'],
    LATEST_POST_URL_UNKNOWN: ['No public link is available for the latest post.', 'Нет публичной ссылки на последний пост.'],
    LATEST_POST_BLOCKED: ['The latest post was excluded from selection.', 'Последний пост исключён из отбора.'],
    POST_OUTDATED: ['The checked post is over 14 days old or its date is invalid.', 'Проверенному посту больше 14 дней или его дата некорректна.'],
    AUDIENCE_UNCONFIRMED: targetReasons.AUDIENCE_UNCONFIRMED,
    POST_UNVERIFIED: ['No post was verified for a comment.', 'Нет подтверждённого поста для комментария.'],
  };
  const channelReason = code => typeof code === 'string' && Object.hasOwn(channelReasons, code)
    ? channelReasons[code] : null;
  const groupFormatReasons = {
    REPLY_QUESTION: ['The latest message asked a question.', 'В последнем сообщении был вопрос.'],
    REPLY_REQUEST: ['The latest message contained a request.', 'В последнем сообщении была просьба.'],
    NO_CUE: ['No question or request detected.', 'Вопроса или просьбы не обнаружено.'],
    STALE: ['The latest message was at least 24 hours old.', 'С последней реплики прошли как минимум сутки.'],
    NO_CONTEXT: ['The latest message could not be verified.', 'Последнее сообщение не удалось проверить.'],
    UNSUITABLE: ['The latest message was unsuitable for a reply.', 'Последнее сообщение не подходило для ответа.'],
    FORMAT_UNAVAILABLE: ['A direct reply was unavailable.', 'Ответ на конкретное сообщение был недоступен.'],
    EXCLUDED: ['A reply was excluded from consideration.', 'Ответ на это сообщение исключён из отбора.'],
  };
  const groupDraftReasons = {
    NEW: ['There was no open draft for this sender.', 'У этого автора не было черновика в группе.'],
    REPLACE: ['The discussion changed. The draft can be updated.', 'Обсуждение изменилось. Черновик можно обновить.'],
    RECENT: ['The draft was created or edited less than 24 hours ago.', 'Черновик создали или изменили меньше суток назад.'],
    UNCHANGED: ['The discussion has not changed enough to update the draft.', 'Существенных изменений в обсуждении нет.'],
    NO_FRESH_CONTEXT: ['No fresh message was verified for an update.', 'Новой реплики для обновления черновика не нашли.'],
    UNSUITABLE_CONTEXT: [
      'The new message was unsuitable for updating the draft. The current draft was kept.',
      'Новая реплика не подошла для обновления черновика. Прежний текст сохранён.',
    ],
    PROTECTED: ['Automatic replacement is unavailable for this draft.', 'Автоматическая замена этого черновика недоступна.'],
    HANDLED: ['This target has already been handled.', 'Эта цель уже обработана.'],
  };
  const reservedTelegramNames = new Set([
    'joinchat', 'share', 'proxy', 'login', 'confirmphone', 'addstickers', 'addemoji', 'invoice',
    'socks', 'resolve', 'addlist', 'boost', 'contact', 'setlanguage', 'privatepost', 'giftcode',
  ]);
  const commentReviews = {
    RESTORED: ['The saved comment returned to review. Confirm it before sending.', 'Комментарий вернулся на согласование. Перед отправкой нужно подтверждение.'],
    ARCHIVED_POST_UNVERIFIED: ['The draft stayed in the archive. The original post could not be verified.', 'Черновик остался в архиве. Не удалось сверить исходный пост.'],
    ARCHIVED_POST_CHANGED: ['The post changed. The previous comment stayed in the archive.', 'Пост изменился. Прежний комментарий остался в архиве.'],
    ARCHIVED_LANGUAGE: ['The archived comment did not pass the language check.', 'Архивный комментарий не прошёл проверку языка.'],
    ARCHIVED_RECHECK: ['The comment stayed in the archive. The earlier check did not record the exact reason.', 'Комментарий остался в архиве. В прежнем отчёте нет точной причины.'],
    ARCHIVED_POLICY: ['Project or account settings do not allow a comment for review.', 'Настройки проекта или аккаунта не позволяют вернуть комментарий на согласование.'],
    ARCHIVED_ACCOUNT: ['The original Telegram account or connection could not be confirmed.', 'Не удалось подтвердить исходный аккаунт Telegram или его подключение.'],
    ARCHIVED_SENDER: ['The original sender is no longer available for channel comments.', 'Не удалось подтвердить, что прежний отправитель может комментировать посты каналов.'],
    ARCHIVED_SLOT: ['The sender’s project assignment changed.', 'Изменилось назначение отправителя в проекте.'],
    ARCHIVED_BASIS: ['The original draft details could not be verified.', 'Не удалось сверить исходные данные черновика.'],
    ARCHIVED_REVISION: ['The draft or plan belongs to a different product version.', 'Версия продукта в черновике или плане отличается от текущей.'],
    ARCHIVED_NO_PLAN: ['No matching plan for this post and sender.', 'Для поста и отправителя нет подходящего плана.'],
    ARCHIVED_AMBIGUOUS: ['Several plans matched the same comment.', 'Для одного комментария подходят несколько планов.'],
    ARCHIVED_OPPORTUNITY: ['Current post details could not be verified against the plan.', 'Не удалось сверить данные поста с текущим планом.'],
    ARCHIVED_REGISTRY: ['The saved channel or its latest post could not be confirmed.', 'Не удалось подтвердить канал или его последний пост в списке сообществ.'],
    ARCHIVED_ACCESS: ['A fresh access check for this post and sender is missing or expired.', 'Нет действующей проверки прав отправителя для этого поста.'],
    ARCHIVED_ACCESS_SCOPE: ['The last access check did not cover this post.', 'Последняя проверка прав не относится к этому посту.'],
    ARCHIVED_ACCESS_REPLACED: ['The comment stayed in the archive. A channel check replaced the post access check during this search.', 'Комментарий остался в архиве. Во время поиска проверка канала заменила проверку прав на конкретный пост.'],
    ARCHIVED_CONFLICT: ['The draft or its plan changed during recovery.', 'При возврате изменились данные черновика или плана.'],
    ARCHIVED_INVALID: ['Saved draft or plan data is incomplete or invalid.', 'Данные черновика или плана неполны или повреждены.'],
  };
  const selectionRow = (item, index) => {
    const handle = item?.handle;
    const validHandle = typeof handle === 'string' && /^[a-z][a-z0-9_]{4,31}$/.test(handle)
      && !reservedTelegramNames.has(handle);
    const name = tr('Target ', 'Цель ') + (index + 1) + (validHandle ? ' · @' + handle : '');
    const mode = targetLabel(targetModes, item?.mode, tr('Format unknown', 'Формат неизвестен'));
    const access = targetLabel(targetAccess, item?.access, tr('Access unknown', 'Нет данных о доступе'));
    const failure = item?.access === 'PRECHECK_FAILED' ? accessFailureLabel(item.access_failure) : '';
    const channel = item?.mode === 'CHANNEL_COMMENT';
    const explanation = channel && validHandle && channelReason(item.channel_reason);
    const reason = explanation ? tr(...explanation) : channel && item.reason === 'PENDING'
      ? targetLabel(commentReviews, item.comment_review, tr('A comment for this post was already awaiting a decision.', 'Комментарий к этому посту уже ожидал решения.'))
      : channel && item.reason === 'PROCESSED'
      ? tr('This sender already processed the post.', 'Для этого отправителя пост уже обработан.')
      : targetLabel(targetReasons, item?.reason, tr('Decision not recorded', 'Нет данных о решении'));
    const duplicate = isCount(item?.duplicates) && item.duplicates
      ? tr('Duplicate records merged · ', 'Объединено повторных записей · ') + item.duplicates : '';
    const context = [mode, access === reason || explanation ? '' : access, duplicate].filter(Boolean).join(' · ');
    const group = item?.mode === 'GROUP_REPLY' || item?.mode === 'STANDALONE_POST';
    const format = group ? targetLabel(groupFormatReasons, item.format_reason, '') : '';
    const draft = group ? targetLabel(groupDraftReasons, item.draft_reason, '') : '';
    const id = item?.latest_message_id;
    const link = group && validHandle && isCount(id) && id > 0 && id < 1e15
      ? safeTelegramLink(`https://t.me/${handle}/${id}`, tr('Open message ↗', 'Открыть сообщение ↗')) : '';
    const evidence = [escapeHtml(format), link].filter(Boolean).join(' ');
    return `<li><strong>${escapeHtml(name)}</strong><small>${escapeHtml(context)}</small>
      ${evidence ? `<span>${evidence}</span>` : ''}
      <span>${escapeHtml(reason)}</span>${failure ? `<small>${escapeHtml(failure)}</small>` : ''}
      ${draft ? `<small>${escapeHtml(draft)}</small>` : ''}</li>`;
  };
  const renderSelection = (result, record) => {
    const count = record?.draftable_targets;
    const selection = record?.target_selection;
    const list = selection?.targets;
    const known = Array.isArray(list) && isCount(selection.total) && list.length <= selection.total
      && (!isCount(count) || count <= selection.total);
    let summary = known && selection.total > 0
      ? tr(`Distinct targets eligible for drafting · ${count} of ${selection.total}`,
          `Уникальные цели для подготовки текста · ${count} из ${selection.total}`)
      : tr(`Distinct targets eligible for drafting at the end of this search · ${count}`,
          `Отдельных площадок или постов для подготовки текста по итогам поиска · ${count}`);
    if (known) {
      const previews = list.filter(item => item?.reason === 'GROUP_DRAFT_AVAILABLE').length;
      const pending = list.filter(item => item?.reason === 'GROUP_DRAFT_PENDING').length;
      if (previews || pending) {
        const partial = selection.partial || list.length < selection.total;
        summary = [
          tr(`Eligible with an assigned sender · ${count} of ${selection.total}`,
            `Цели с подходящим отправителем · ${count} из ${selection.total}`),
          partial ? tr('See group draft details below', 'Подробности по групповым черновикам ниже') : '',
          !partial && previews ? tr(`Eligible for preview only · ${previews}`, `Только для просмотра · ${previews}`) : '',
          !partial && pending ? tr(`Groups with an open draft · ${pending}`, `Группы с черновиком · ${pending}`) : '',
        ].filter(Boolean).join('. ');
      }
      const {draftable_channels:channels, draftable_groups:groups} = selection;
      if (isCount(channels) && isCount(groups) && channels + groups === count) {
        summary += '. ' + tr(`Channel posts · ${channels}. Group conversations · ${groups}.`,
          `Посты каналов · ${channels}. Обсуждения в группах · ${groups}.`);
      }
      const recent = record.new_comment_channels;
      const since = statusTime(recent?.since);
      if (since && isCount(recent?.count)) {
        summary += ' ' + tr(`New channels with a post eligible for a comment since ${since} · ${recent.count}.`,
          `Новые каналы с доступными комментариями с ${since} · ${recent.count}.`);
      }
    }
    setOptionalText(result.querySelector('[data-latest-search-targets]'), isCount(count) ? summary : '');
    const node = result.querySelector('[data-target-selection]');
    let markup = '';
    if (known && list.length) {
      const shown = list.slice(0, 50);
      const note = tr('Each target is a community or post. It may have several access checks or none.',
        'Цель — сообщество или пост. У одной цели может быть несколько проверок доступа или ни одной.');
      const part = selection.partial || shown.length < selection.total
        ? tr(`Partial list · showing ${shown.length} of ${selection.total}`, `Показана часть целей · ${shown.length} из ${selection.total}`) : '';
      markup = `<p>${note}</p>${part ? `<p>${part}</p>` : ''}<ul>${shown.map(selectionRow).join('')}</ul>`;
    } else if (record?.access && (!known || selection.total > 0)) {
      markup = `<p>${tr('Individual target details were not recorded for this search.',
        'Для этого поиска не сохранены подробности по отдельным целям.')}</p>`;
    }
    if (node.innerHTML !== markup) node.innerHTML = markup;
    node.hidden = !markup;
  };
  const renderSearchResult = (root, cached, value, readState) => {
    const record = cached?.latestSearch;
    const recordedCompletion = scheduleLabel(record?.completed_at);
    const heading = recordedCompletion && record.manual === true
      ? tr('Last completed search · manual', 'Последний завершённый поиск · внеплановый')
      : tr('Last completed search', 'Последний завершённый поиск');
    const completed = recordedCompletion || scheduleLabel(value?.last_success_at);
    const access = recordedCompletion ? accessCounts(record.access) : null;
    const overview = root.querySelector('.task-latest-search');
    if (overview) {
      const accessSummary = access ? (access.checked
        ? tr(`${countText(access.checked, 'access check')}, ${access.ready} confirmed`,`Проверок доступа · ${access.checked}, право писать подтверждено · ${access.ready}`)
        : tr('No targets checked for write access','Право писать ни на одной площадке не проверялось')) : tr('Result details not recorded','Подробности результата не сохранены');
      setOptionalText(overview, completed ? `${heading} · ${completed} ${tr('MSK','МСК')} · ${accessSummary}` : '');
    }
    const result = root.querySelector('[data-latest-search-result]');
    if (!result) return;
    setText(result.querySelector('[data-latest-search-heading]'), heading);
    const prospect = cached?.additionalCommunitySearch;
    const time = scheduleLabel(prospect?.started_at);
    const sources = Array.isArray(prospect?.stages) ? prospect.stages : [];
    const detail = sources.filter(stage => ['native', 'catalog'].includes(stage.stage))
      .map(stage => {
        const count = similarCheck(stage) || (stage.candidate_count > 0
          ? tr(`(${countText(stage.candidate_count, 'candidate')})`, `(кандидатов: ${stage.candidate_count})`) : '');
        const summary = [serviceCopy(stage.label), serviceCopy(stage.detail), count].filter(Boolean).join(' ');
        return [summary, searchLanguages(stage)].filter(Boolean).join(' · ').replace(/\.$/, '');
      });
    const links = sources.find(stage => stage.stage === 'registry')?.linked_community_count;
    if (isCount(links) && links > 0) detail.unshift(tr(`${countText(links, 'new community reference')} saved for verification`,`На проверку добавлено ссылок на сообщества · ${links}`));
    const prospectText = time ? tr(`Additional community search · ${time} MSK. ${detail.join('. ')}`,`Дополнительный поиск сообществ · ${time} МСК. ${detail.join('. ')}`) : '';
    setOptionalText(result.querySelector('[data-additional-community-search]'), prospectText);
    const counts = result.querySelector('[data-latest-search-counts]');
    counts.hidden = !access;
    counts.querySelectorAll('[data-access-count]').forEach(node => setText(node, access ? String(access[node.dataset.accessCount]) : ''));
    setOptionalText(result.querySelector('[data-latest-search-completed]'), completed ? `${completed} ${tr('MSK','МСК')}` : '');
    setOptionalText(result.querySelector('[data-latest-search-access-note]'), completed ? accessNote(access)
      : cached ? 'No completed Telegram search is recorded yet.'
      : readState === 'FAILED' ? 'The last search result could not be read.' : 'Reading the last search result…');
    const prepared = recordedCompletion ? record.drafts_prepared : null;
    renderSelection(result, recordedCompletion ? record : null);
    const drafts = !isCount(prepared)
      ? tr('Drafts are prepared separately. Open the Review queue to see current drafts.',
          'Партизан готовит тексты отдельно. Актуальные черновики видны в очереди согласования.')
      : prepared === 0 ? 'No drafts were prepared in this search.'
      : tr(`${countText(prepared, 'draft')} prepared from this search.`,`По результатам поиска подготовлено черновиков · ${prepared}.`);
    setOptionalText(result.querySelector('[data-latest-search-drafts]'), completed ? drafts : '');
    const joins = record?.membership;
    const verified = recordedCompletion && joins && [joins.attempted, joins.joined_and_ready,
      joins.already_ready, joins.blocked].every(isCount) && joins.attempted > 0
      && joins.attempted === joins.joined_and_ready + joins.already_ready + joins.blocked;
    setOptionalText(result.querySelector('[data-latest-search-membership]'), verified ? tr(
      `Membership checks during search · ${joins.attempted}. Joined and verified · ${joins.joined_and_ready}. Already had access · ${joins.already_ready}. Access unconfirmed · ${joins.blocked}.`,
      `Проверки участия за весь поиск · ${joins.attempted}. Вступили и подтвердили доступ · ${joins.joined_and_ready}. Уже был доступ · ${joins.already_ready}. Доступ не подтверждён · ${joins.blocked}.`
    ) : '');
    result.querySelector('.activity-v5-search-details').hidden = !completed && !prospectText;
  };

  const placeActivityPublication = (root, outcome, publishing, execution, limits, state) => {
    const notice = root.querySelector('.activity-v5-publication');
    if (!notice) return;
    const details = root.querySelector('.activity-v5-publishing-details');
    const stopped = ['PAUSED', 'OFF', 'RESEARCH_ONLY'].includes(state);
    const showLimit = !stopped && limits?.state === 'WAITING_LIMIT';
    const showCheck = !stopped && !showLimit && ['BLOCKED', 'FAILED'].includes(execution?.state);
    const place = (node, target) => {
      if (node.parentElement !== target) target.append(node);
    };
    place(outcome, showCheck ? notice : details);
    place(publishing, showLimit ? notice : details);
    notice.hidden = !showCheck && !showLimit;
  };

  const manualBusy = run => ['QUEUED','RUNNING'].includes(run?.state);

  const manualReasons = {
    PAUSED: ['Resume Partizan to search.', 'Для поиска возобновите работу проекта.'],
    INACTIVE: ['Telegram acquisition is off.', 'Привлечение через Telegram выключено.'],
    SETUP_REQUIRED: ['Check your Telegram settings.', 'Проверьте настройки Telegram.'],
    SEARCH_IN_PROGRESS: ['A search is already running.', 'Поиск уже идёт.'],
    RETRY: ['Waiting for a retry.', 'Ожидаем повторной проверки.'],
    FLOOD_WAIT: ['Telegram requested a pause.', 'Telegram запросил паузу.'],
    COOLDOWN: ['Wait before starting another search.', 'Между запусками нужна пауза.'],
    DISABLED: ['Source disabled.', 'Источник выключен.'],
    NO_CATEGORY: ['No matching catalog category.', 'Нет подходящей категории в каталоге.'],
    RESERVE_FULL: ['Address reserve full.', 'Резерв адресов заполнен.'],
    NO_CHANNELS: ['No eligible channels.', 'Нет подходящих каналов.'],
    SIMILAR_NEEDS_TEXT_SEARCH: ['Run a Telegram text search first.', 'Сначала нужен текстовый поиск в Telegram.'],
  };
  const checkReasons = {
    ...manualReasons,
    NO_ELIGIBLE_CHANNELS: ['No verified channels with access.', 'Нет подтверждённых каналов с доступом.'],
    INSPECTION_UNAVAILABLE: ['Post checks unavailable.', 'Проверка постов недоступна.'],
    INSPECTION_FAILED: ['Could not check posts.', 'Не удалось проверить посты.'],
    PARTIAL_INSPECTION: ['Only some channels were checked.', 'Проверена только часть каналов.'],
    TELEGRAM_FLOOD_WAIT: manualReasons.FLOOD_WAIT,
    SIMILAR_CHANNELS_DISABLED: ['Channels disabled.', 'Поиск каналов выключен.'],
    SIMILAR_CHANNELS_COOLDOWN: ['Recommendations on cooldown.', 'Пауза между запросами рекомендаций.'],
    SIMILAR_NO_ELIGIBLE_SEED: ['No suitable starting channel.', 'Нет подходящего исходного канала.'],
  };
  const checkMessages = {
    SIMILAR_SEED_UNAVAILABLE: 'The original channel could not be verified',
    NATIVE_QUERY_NOT_PLANNED: 'No new Telegram query was planned',
    NATIVE_RESEARCH_UNAVAILABLE: 'Telegram research is unavailable',
    NATIVE_QUERY_ALREADY_ATTEMPTED: 'Recent Telegram query is on cooldown',
    NATIVE_DAY_CLAIMED: 'This Telegram search was already reserved',
    NATIVE_QUERY_HISTORY: 'Waiting for a recent search term to become eligible again',
    RETRYABLE_FAILED: 'Research source failed; can retry later',
    TGSTAT_HTTP_403: 'TGStat denied access to the catalog (HTTP 403).',
    TGSTAT_HTTP_429: 'TGStat limited the request rate (HTTP 429).',
    TGSTAT_HTTP_503: 'The TGStat catalog was unavailable (HTTP 503).',
    FORMAT_UNKNOWN: 'Catalog response could not be read',
    SOURCE_UNAVAILABLE: 'Public catalog is temporarily unavailable',
    SOURCE_HTTP_ERROR: 'Public catalog did not respond successfully',
    NO_VALID_COMMUNITIES: 'No valid public communities in the catalog response',
  };
  const sourceCounts = {
    POSTS: [['Channels checked','Проверено каналов'], ['Recent posts (14 days)','Постов за 14 дней'], ['New posts saved','Сохранено новых']],
    LINKS: [['Saved communities checked','Проверено сообществ'], ['Links before filtering','Ссылок до отбора'], ['New addresses queued','Новых адресов']],
    NATIVE: [['Results checked','Проверено результатов'], ['Unseen communities','Новых сообществ'], ['Queued for checks','Добавлено на проверку']],
    SIMILAR: [['Starting channels','Исходных каналов'], ['Recommendations','Рекомендаций'], ['Queued for checks','Добавлено на проверку']],
    TGSTAT: [null, ['Catalog candidates','Кандидатов из каталога'], ['Saved to reserve','Добавлено в резерв']],
    SEARXNG: [['Search results','Результатов поиска'], ['Unique Telegram addresses','Уникальных адресов Telegram'], ['Saved to reserve','Добавлено в резерв']],
  };
  const sourceReport = (row, option) => {
    if (!row) return '';
    const {source, status, reason, attempted, query, language, engine, handles} = row;
    const outcome = targetLabel({
      COMPLETED: ['Completed', 'Выполнено'], SKIPPED: ['Skipped', 'Пропущено'], FAILED: ['Failed', 'Ошибка'],
    }, status, '');
    const stamp = statusTime(row.recorded_at);
    if (!outcome || !stamp) return '';
    const lines = [outcome + ' · ' + stamp];
    if (source === 'LINKS' && status === 'COMPLETED') lines.push(tr('Saved data only', 'По сохранённым данным'));
    else if (typeof attempted !== 'boolean') lines.push(tr('Request unconfirmed', 'Нет подтверждения запроса'));
    else if (attempted) lines.push(tr('Request sent', 'Запрос отправлен'));
    else lines.push(source === 'SIMILAR' ? tr('No request sent for recommendations', 'Без запроса рекомендаций')
      : tr('No request sent', 'Без запроса'));
    if (status !== 'COMPLETED' && !(reason === 'COOLDOWN' && option?.reason === reason)) {
      const web = webOutcomes();
      const detail = Object.hasOwn(checkMessages, reason) ? serviceCopy(checkMessages[reason])
        : Object.hasOwn(web, reason) ? web[reason] : targetLabel(checkReasons, reason, tr('Reason unavailable', 'Причина неизвестна'));
      lines.push(detail);
    }
    const retry = statusTime(row.retry_at);
    if (retry && retry !== statusTime(option?.retry_at)) lines.push(tr('Earliest retry on record', 'Срок повтора по отчёту') + ' · ' + retry);
    const terms = [engine === 'bing' ? 'Bing' : engine === 'duckduckgo' ? 'DuckDuckGo' : '',
      ['ru','en'].includes(language) && language.toUpperCase(),
      ['CHANNEL','GROUP'].includes(row.surface) && webKinds()[row.surface]];
    if (source === 'TGSTAT' && ['tech','business','marketing','education','erotica'].includes(row.category))
      terms.push(tr('Category ', 'Категория ') + row.category);
    if (typeof query === 'string' && query.length <= 160 && (source === 'SEARXNG' ? webPhrase.test(query)
        : source === 'NATIVE' && /^[A-Za-zА-Яа-яЁё0-9 -]{2,66}$/.test(query))) terms.push('«' + query + '»');
    lines.push(terms.filter(Boolean).join(' · '));
    const counts = ['checked','found','added'].map((field, index) => {
      const label = sourceCounts[source][index];
      return label && isCount(row[field]) && tr(...label) + ' ' + row[field];
    });
    lines.push(counts.filter(Boolean).join(' · '));
    if (Array.isArray(handles)) lines.push(handles.slice(0, 20).filter(name => typeof name === 'string'
      && /^[a-z][a-z0-9_]{4,31}$/.test(name) && !reservedTelegramNames.has(name)
      && !/bot$|__|_$|^(?:oauth|auction)$/.test(name)).map(name => '@' + name).join(', '));
    return lines.filter(Boolean).join('\n');
  };

  const findSource = (rows, source) => Array.isArray(rows) ? rows.find(row => row?.source === source) : null;
  const renderSourceChecks = (box, run, attempt, blocked, ready) => {
    const checks = box.querySelector('[data-source-checks]');
    const supported = Array.isArray(run?.options) && run.options.some(option => Object.hasOwn(sourceNames, option?.source));
    checks.hidden = !supported;
    if (!supported) checks.open = false;
    setText(checks.querySelector('[data-source-title]'), tr('Check sources', 'Проверить источники'));
    setText(checks.querySelector('#source-note'), tr(
      'Save new posts and leads without joining, drafting or publishing. Scheduled limits apply. Telegram search and similar channels share a limit. Run all prioritizes similar channels.',
      'Сохраняем посты и адреса без вступлений, черновиков и публикаций. Лимиты общие с плановым поиском. Поиск в Telegram и похожие каналы делят один лимит. При общем запуске первыми идут рекомендации.'));
    const active = attempt ? attempt.source : run?.source;
    const title = active === 'ALL' ? tr('All sources', 'Все источники') : targetLabel(sourceNames, active, '');
    const status = attempt?.posting ? tr('Requesting…', 'Отправляем запрос…')
      : attempt?.failed ? tr('Could not confirm. Retry the same check.', 'Нет подтверждения. Повторите эту проверку.')
      : targetLabel({
        QUEUED: ['Queued · usually starts within 5 minutes', 'В очереди · обычно стартует в течение 5 минут'],
        RUNNING: ['Checking…', 'Идёт проверка…'], COMPLETED: ['Check finished', 'Проверка завершена'],
        CANCELLED: ['Cancelled', 'Проверка отменена'], EXPIRED: ['Request expired', 'Срок запроса истёк'],
        FAILED: ['Check failed', 'Проверка не удалась'],
      }, run?.state, '');
    const message = title && status ? [title, status, !attempt && !manualBusy(run) && statusTime(run.completed_at)].filter(Boolean).join(' · ') : '';
    setText(checks.querySelector('[data-source-status]'), message ? ' · ' + message : '');
    for (const button of checks.querySelectorAll('[data-request-source]')) {
      const source = button.dataset.requestSource;
      const option = findSource(run?.options, source);
      const report = findSource(run?.reports, source);
      const row = button.parentElement;
      row.hidden = !option && !report;
      setText(button, targetLabel(sourceNames, source, ''));
      button.disabled = !ready || Boolean(blocked || attempt?.posting || manualBusy(run)) || option?.can_request !== true;
      const reason = blocked || option?.reason;
      const retry = !blocked && statusTime(option?.retry_at);
      const cause = source === 'ALL' && !blocked && reason !== 'SEARCH_IN_PROGRESS'
        ? tr('No sources available.', 'Нет доступных источников.')
        : reason === 'COOLDOWN' && retry ? '' : targetLabel(manualReasons, reason, tr('Unavailable.', 'Пока недоступно.'));
      const note = button.disabled && !attempt?.posting && !manualBusy(run) && (reason || !option?.can_request)
        ? [cause, retry && tr(`Try after ${retry}.`, `Повторить после ${retry}.`)].filter(Boolean).join(' ') : '';
      setOptionalText(row.querySelector('[data-source-reason]'), note);
      if (source !== 'ALL') {
        const summary = row.querySelector('[data-source-report]');
        summary.dataset.outcome = report?.status || '';
        setOptionalText(summary, sourceReport(report, option));
      }
    }
  };

  const renderManualSearch = (root, run, activityState, readState) => {
    const box = root.querySelector('[data-manual-search]');
    if (!box) return;
    const attempt = manualAttempt?.projectId === currentProjectId() ? manualAttempt : null;
    const sharedBlock = ({PAUSED:'PAUSED', OFF:'INACTIVE', RESEARCH_ONLY:'INACTIVE',
      ACTION_REQUIRED:'SETUP_REQUIRED', SEARCHING:'SEARCH_IN_PROGRESS'})[activityState];
    renderSourceChecks(root, run, attempt, sharedBlock, readState === 'READY');
    box.hidden = !run;
    const button = box.querySelector('button');
    if (!run) {
      button.disabled = true;
      setOptionalText(box.querySelector('[data-manual-status]'), '');
      setText(box.querySelector('#manual-search-note'), '');
      return;
    }
    const posting = !attempt?.source && attempt?.posting;
    const busy = !run.source && manualBusy(run);
    const blocked = sharedBlock || run.reason;
    button.disabled = Boolean(attempt?.posting || manualBusy(run) || blocked || readState !== 'READY' || run.can_request !== true);
    setText(button, posting ? tr('Requesting…','Отправляем запрос…')
      : busy && run.state === 'QUEUED' ? tr('Search queued','Поиск в очереди')
      : busy ? tr('Searching…','Поиск идёт…')
      : tr('Start search','Запустить поиск'));
    const status = !run.source && ({
      QUEUED: tr('Usually starts within 5 minutes.', 'Обычно поиск начинается в течение 5 минут.'),
      RUNNING: tr('Checking Telegram communities.', 'Проверяем сообщества в Telegram.'),
      COMPLETED: tr('Search request completed', 'Запрос выполнен'),
      CANCELLED: tr('Manual search cancelled', 'Внеплановый поиск отменён'),
      EXPIRED: tr('Manual search request expired', 'Срок запроса на поиск истёк'),
      FAILED: tr('Manual search failed', 'Внеплановый поиск не удался'),
    })[run.state];
    const retry = statusTime(run.retry_at);
    const reason = targetLabel(manualReasons, blocked, '');
    const limits = tr('Regular search may prepare drafts. The schedule and limits stay the same.',
      'Обычный поиск может подготовить черновики. Расписание и лимиты сохраняются.');
    const joins = run.joins_allowed === true
      ? tr('Partizan may join eligible groups.', 'Партизан может вступить в подходящие группы.')
      : tr('Auto-join is off.', 'Автовступления выключены.');
    const message = posting ? '' : !attempt?.source && attempt?.failed && !busy && !blocked
      ? tr('Could not confirm the request. Please try again.', 'Не удалось подтвердить запуск. Попробуйте ещё раз.')
      : status ? [status, !busy && statusTime(run.completed_at)].filter(Boolean).join(' · ') : '';
    setOptionalText(box.querySelector('[data-manual-status]'), message);
    const unavailable = reason || tr('Search is unavailable.', 'Поиск пока недоступен.');
    setText(box.querySelector('#manual-search-note'), busy || posting || (run.can_request === true && !blocked)
      ? `${limits} ${joins}` : [unavailable, retry && tr(`Try after ${retry}.`, `Повторить можно после ${retry}.`)].filter(Boolean).join(' '));
  };

  const renderActivityStatus = () => {
    const projectId = currentProjectId();
    const cached = activitySnapshot?.projectId === projectId ? activitySnapshot : null;
    const known = workspaceSnapshot?.projectId === projectId ? workspaceSnapshot.data : null;
    const readState = discoveryReadState?.projectId === projectId ? discoveryReadState.status : null;
    let value = cached?.data || null;
    if (value) {
      value = { ...value };
      const server = new Date(value.as_of).getTime();
      const now = Number.isFinite(server) ? server + Date.now() - cached.receivedAt : Date.now();
      const next = new Date(value.next_at).getTime();
      if (['SCHEDULED', 'RETRY_SCHEDULED'].includes(value.state) && (!value.next_at || !Number.isFinite(next))) {
        value.state = 'NOT_SCHEDULED'; value.next_at = null;
      }
      if (value.next_at && Number.isFinite(next) && next <= now) {
        if (['SCHEDULED', 'RETRY_SCHEDULED'].includes(value.state)) value.state = 'DELAYED';
        value.overdue_at = value.next_at; value.next_at = null;
      }
      const started = new Date(value.started_at).getTime();
      if (value.state === 'SEARCHING' && value.started_at && now - started > 30 * 60000) {
        value.state = 'DELAYED'; value.overdue_at = value.started_at; value.started_at = null;
      }
      if (['PAUSED', 'OFF', 'RESEARCH_ONLY', 'NOT_SCHEDULED'].includes(value.state)) value.next_at = null;
      if (value.publishing?.state === 'WAITING_LIMIT' && new Date(value.publishing.next_allowed_at).getTime() <= now)
        value.publishing = {...value.publishing, state:'READY_FOR_CHECK', next_allowed_at:null, message:'The saved limit window has elapsed. A new publishing check is needed.'};
    }
    const channel = known?.channels?.find(item => item.platform === 'TELEGRAM');
    // Canonical workspace refresh immediately reflects a pause/channel switch,
    // while the fresh read-only discovery response is still in flight.
    if (known?.autopilot?.autopilot_status === 'PAUSED') value = { ...(value || {}), state: 'PAUSED', next_at: null };
    else if (channel?.mode === 'OFF') value = { ...(value || {}), state: 'OFF', channel_mode: 'OFF', next_at: null };
    const state = value?.state || (readState === 'LOADING' ? 'LOADING' : 'UNAVAILABLE');
    const upcoming = statusTime(value?.next_at);
    const ru = document.documentElement.lang === 'ru';
    const scheduledTitle = upcoming ? (ru ? `Следующий поиск · ${upcoming}` : `Next search at ${upcoming}`) : 'Next search is scheduled';
    const retryTitle = upcoming ? (ru ? `Повтор поиска · ${upcoming}` : `Search will retry at ${upcoming}`) : 'Search will retry';
    const states = {
      SCHEDULED: ['Scheduled', scheduledTitle, 'Telegram is enabled. Partizan will check for new opportunities automatically.'],
      SEARCHING: ['In progress', 'Searching for new opportunities', 'A recent search has started. Partizan is checking the available research sources.'],
      PAUSED: ['Paused', 'Partizan is paused', 'New automatic acquisition is paused. A search already in progress may still finish. Your results are saved.'],
      ACTION_REQUIRED: ['Action needed', 'Reconnect Telegram to continue', 'Reconnect your account for account-based Telegram activity. Public-source research may still continue.'],
      DELAYED: ['Delayed', 'The scheduled search is delayed', 'The planned start or completion has not been confirmed. A new start time is not available yet.'],
      RETRY_SCHEDULED: ['Retry scheduled', retryTitle, 'The last search could not finish. Another attempt is scheduled; no action is needed from you.'],
      OFF: ['Off', 'Telegram is off', 'Saved results and publication history remain available.'],
      RESEARCH_ONLY: ['Research only', 'Telegram is in research-only mode', 'Automatic acquisition through this channel is not enabled.'],
      NOT_SCHEDULED: ['Not scheduled', 'Next search time is not available', 'No future automatic search is confirmed. You can check the channel setup in Channels.'],
      UNAVAILABLE: ['Unavailable', 'Activity status is unavailable', 'The latest status could not be read. The next search time is not confirmed.'],
      LOADING: ['Loading', 'Reading activity status…', 'The latest search and schedule are being checked.'],
    };
    const labels = states[state] || states.UNAVAILABLE;
    for (const [root, prefix] of [[document.querySelector('#growth-dashboard .growth-run-state, #growth-dashboard .telegram-activity-card'), 'growth-run'], [document.getElementById('discovery-activity-status'), 'discovery-run']]) {
      if (!root) continue;
      ensureStatusCard(root, prefix); root.dataset.projectId = projectId || ''; root.dataset.activityState = state;
      const put = (field, text) => { const node = root.querySelector(`[data-activity-field="${field}"]`); if ((window.PartizanLocale?.originalText(node) ?? node.textContent) !== text) node.textContent = text; };
      let next = value?.next_at ? scheduleLabel(value.next_at) : 'Not confirmed';
      if (state === 'PAUSED') next = 'Paused · Waiting for resume';
      if (state === 'OFF' || state === 'RESEARCH_ONLY') next = 'Automatic search is not enabled';
      if (state === 'SEARCHING') next = value.started_at ? tr(`Started ${scheduleLabel(value.started_at)}`,`Начат ${scheduleLabel(value.started_at)}`) : 'Start time not available';
      put('badge', labels[0]); put('title', labels[1]); put('copy', labels[2]);
      root.querySelector('[data-activity-field="copy"]').hidden =
        prefix === 'discovery-run' && state === 'SCHEDULED';
      put('last', scheduleLabel(value?.last_success_at) || 'Not available');
      renderSearchResult(root, cached, value, readState);
      renderManualSearch(root, cached?.discovery?.manual_search, state, readState);
      put('publication', scheduleLabel(value?.last_publication_at) || 'Not available');
      put('nextLabel', state === 'SEARCHING' ? 'Current search' : state === 'RETRY_SCHEDULED' ? 'Next attempt' : 'Next search');
      put('next', next);
      put('channel', ({ AUTO: 'Enabled', OFF: 'Off', RESEARCH_ONLY: 'Research only' })[value?.channel_mode] || 'Not available');
      put('connection', ({ CONNECTED: 'Connected', NOT_CONNECTED: 'Not connected' })[value?.connection_state] || 'Not available');
      const attempt = ({ COMPLETED: tr('Completed','Завершён'), FAILED: tr('Failed','Не завершился'), SEARCHING: tr('In progress','В процессе'), UNCONFIRMED: tr('Completion not confirmed','Завершение не подтверждено') })[value?.attempt_state];
      put('attempt', value?.last_attempt_at ? `${attempt || tr('Recorded','Записан')} · ${scheduleLabel(value.last_attempt_at)}` : 'Not available');
      put('permission', value?.publishing?.state === 'REVIEW_REQUIRED'
        ? tr('Every message needs your approval', 'Каждое сообщение требует вашего согласования')
        : ({ ENABLED: 'Permission saved · Normal execution checks still apply', PAUSED: 'Automatic publications paused', REVOKED: 'Permission revoked', NOT_CONFIGURED: 'Automatic publication permission not configured' })[value?.publication_permission] || 'Not available');
      root.querySelector('[data-overdue-row]').hidden = !value?.overdue_at;
      put('overdue', scheduleLabel(value?.overdue_at) || 'Not available');
      let action = state === 'ACTION_REQUIRED' ? 'CONNECT' : ['OFF', 'RESEARCH_ONLY', 'NOT_SCHEDULED'].includes(state) ? 'CHANNELS' : '';
      if (!root.querySelector('#growth-run-controls') && state === 'PAUSED'
          && document.querySelector('#resume-button:not(.hidden)')) action = 'RESUME';
      const actionLabel = ({ CONNECT: 'Reconnect Telegram', CHANNELS: 'Manage Telegram →', RESUME: 'Resume Partizan', PAUSE: 'Pause Partizan' })[action];
      const markup = action ? `<button type="button" class="telegram-activity-action${['CONNECT', 'RESUME'].includes(action) ? ' is-primary' : ''}" data-activity-action="${action}">${actionLabel}</button>` : '';
      const actions = root.querySelector('[data-activity-actions]'); if (actions.innerHTML !== markup) actions.innerHTML = markup;
      let outcome = root.querySelector('.telegram-activity-outcome');
      if (!outcome) {
        outcome = document.createElement('p');
        outcome.className = 'telegram-activity-outcome';
        (root.querySelector('[data-latest-search-result]') || root.querySelector('.telegram-activity-heading')).after(outcome);
      }
      const executionLabel = ru ? 'Проверка отправки' : 'Publishing check';
      const executionTime = statusTime(value?.execution?.recorded_at);
      const executionMessage = serviceCopy(value?.execution?.message);
      const executionOutcome = executionMessage
        ? `${[executionLabel, executionTime].filter(Boolean).join(' · ')}: ${executionMessage}`
        : '';
      setOptionalText(outcome, executionOutcome);
      let publishing = root.querySelector('.telegram-publishing-status');
      if (!publishing) {
        publishing = document.createElement('p');
        publishing.className = 'telegram-publishing-status';
        publishing.setAttribute('role', 'status');
        outcome.after(publishing);
      }
      const limits = value?.publishing;
      const limitMessage = serviceCopy(limits?.message) ?? '';
      const limitTiming = limits?.state === 'WAITING_LIMIT' ? tr(
        ' Up to '+limits.max_publishes_per_day+' confirmed publication(s) per rolling 24 hours. Next publication check allowed after '+statusTime(limits.next_allowed_at)+'. This is not a scheduled send.',
        ' За скользящие 24 часа — не более '+limits.max_publishes_per_day+' подтверждённых публикаций. Следующая проверка возможности отправки — после '+scheduleLabel(limits.next_allowed_at)+' МСК. Это не запланированная отправка.'
      ) : '';
      const publishingCopy = ['PAUSED','OFF','RESEARCH_ONLY'].includes(state)
        ? (state==='PAUSED'?'Automatic publication is paused.':'Automatic publication is not enabled for this channel.')
        : limits ? limitMessage + limitTiming : '';
      setOptionalText(publishing, publishingCopy);
      placeActivityPublication(root, outcome, publishing, value?.execution, limits, state);
    }
    window.PartizanWorkspaceV3?.compactStatus();
    window.dispatchEvent(new CustomEvent('partizan:telegram-search-rendered', {detail:{
      projectId, completedAt:cached?.latestSearch?.completed_at || value?.last_success_at,
      checked:accessCounts(cached?.latestSearch?.access)?.checked,
      lastPublicationAt:value?.last_publication_at,
      attemptAt:value?.last_attempt_at,
      attemptState:value?.attempt_state,
      asOf:value?.as_of,
      executionAt:value?.execution?.recorded_at,
      executionState:value?.execution?.state,
      executionReason:value?.execution?.reason_code,
      additionalStartedAt:cached?.additionalCommunitySearch?.started_at,
    }}));
  };

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-activity-action]');
    if (!button || button.closest('.telegram-activity-card')?.dataset.projectId !== currentProjectId()) return;
    const action = button.dataset.activityAction;
    if (action === 'PAUSE' || action === 'RESUME') {
      const native = document.getElementById(action === 'PAUSE' ? 'pause-button' : 'resume-button');
      if (native && !native.classList.contains('hidden') && !native.disabled) native.click();
    } else {
      document.querySelector('.ws-nav [data-tab="channels"]')?.click();
      document.querySelector('[data-design-manage="TELEGRAM"]')?.click();
    }
  });

  const discoveryStatus = status => ({
    COMPLETED: tr('Checked','Проверено'),
    NO_FIT: tr('No match','Нет совпадений'),
    STAGED_UNVERIFIED: tr('Saved for verification','Сохранено для проверки'),
    FAILED_RETRYABLE: tr('Retry needed','Нужна повторная проверка'),
    DEFERRED_COOLDOWN: tr('Deferred','Запрос отложен'),
    DEFERRED_RATE_LIMIT: tr('Paused','На паузе'),
    SKIPPED_DISABLED: tr('Off','Выключено'),
    SKIPPED_SUFFICIENT: tr('Covered','Достаточно результатов'),
    SKIPPED_NO_CANDIDATES: tr('No candidates','Нет кандидатов'),
    SKIPPED_OTHER_SOURCE: tr('Skipped','Пропущено'),
    BLOCKED: tr('Unavailable','Недоступно'),
    BUDGET_EXHAUSTED: tr('Budget limit','Лимит бюджета'),
    NOT_APPLICABLE: tr('Not needed','Не требовалось'),
  })[status] || tr('Not checked','Не проверено');

  const renderDiscovery = data => {
    const panel = ensureDiscoveryPanel();
    if (!panel) return;
    activitySnapshot = {
      projectId: currentProjectId(), discovery: data, data: data?.activity || null,
      latestSearch: data?.latest_search || null, additionalCommunitySearch: data?.additional_community_search || null,
      receivedAt: Date.now(),
    };
    renderActivityStatus();
    panel.classList.remove('hidden');
    renderSources(panel, data);
  };

  const linkDiagnostics = stage => {
    const links = stage?.stage === 'registry' && stage.link_diagnostics;
    if (!links) return '';
    const reasons = {
      duplicate: tr('Repeated destinations', 'Повторные ссылки на тот же адрес'),
      self_link: tr('Links back to the source', 'Ссылки на само сообщество'),
      restricted: tr('Restricted communities', 'Сообщества с ограничениями'),
      private: tr('Private links and invites', 'Закрытые ссылки и приглашения'),
      bot: tr('Bot links', 'Ссылки на ботов'),
      unsupported: tr('Service or unsupported links', 'Служебные или неподдерживаемые ссылки'),
      deferred: tr('Over the link limit', 'Сверх лимита ссылок'),
    };
    // Each link in this snapshot has exactly one outcome. Never fill gaps in an older report with zeros.
    const outcomes = ['added', 'known', ...Object.keys(reasons)];
    if (!['sources', 'found', ...outcomes].every(key => isCount(links[key]))
        || outcomes.reduce((sum, key) => sum + links[key], 0) !== links.found
        || (!links.sources && links.found)
        || (stage.linked_community_count != null && links.added !== stage.linked_community_count)) return '';
    const summary = links.sources ? [
      tr('Communities scanned', 'Проверено сообществ') + ' · ' + links.sources,
      tr('Telegram links found', 'Найдено ссылок Telegram') + ' · ' + links.found,
      tr('Already in the registry', 'Уже в базе') + ' · ' + links.known,
      tr('New addresses saved for verification', 'Новых адресов добавлено для проверки') + ' · ' + links.added,
    ].join('. ') : tr('No suitable communities to scan for links.', 'Нет подходящих сообществ для поиска по ссылкам.');
    const breakdown = Object.entries(reasons).filter(([key]) => links[key])
      .map(([key, label]) => label + ' · ' + links[key]).join('. ');
    return `<div data-link-diagnostics data-i18n-ignore>
      <small><b>${tr('Links from posts, buttons, descriptions and linked channels', 'Ссылки из постов, кнопок, описаний и связанных каналов')}</b></small>
      <small>${escapeHtml(summary)}</small>${breakdown ? `<small>${escapeHtml(breakdown)}</small>` : ''}
    </div>`;
  };

  const stageCounts = stage => {
    const similar = similarCheck(stage);
    if (similar) return `<small data-i18n-ignore>${escapeHtml(similar)}</small>`;
    const parts = [];
    const batch = stage.registry_batch;
    if (stage.stage === 'registry' && batch && [batch.verified, batch.unavailable, batch.retry].every(isCount)) {
      const size = batch.verified + batch.unavailable + batch.retry;
      if (size > 0 && size <= 3) {
        parts.push(tr(`Selected this pass · ${size}. Read · ${batch.verified}. Unavailable · ${batch.unavailable}. Retry · ${batch.retry}.`,
          `В этом проходе выбрано · ${size}. Прочитано · ${batch.verified}. Недоступно · ${batch.unavailable}. Повторить · ${batch.retry}.`));
      }
    }
    if (isCount(stage.inspected_count)) {
      parts.push(tr('Communities inspected', 'Проверено сообществ') + ' · ' + stage.inspected_count);
      if (isCount(stage.unseen_count) && stage.unseen_count <= stage.inspected_count)
        parts.push(tr('Previously unknown', 'Из них ранее не было в базе') + ' · ' + stage.unseen_count);
    }
    if (stage.inspection_partial === true)
      parts.push(tr('Some communities could not be checked.', 'Часть сообществ проверить не удалось.'));
    if (stage.candidate_count > 0 || (isCount(stage.inspected_count) && stage.candidate_count === 0)) {
      const label = stage.stage === 'registry'
        ? tr('Saved records', 'Записей в базе') : tr('Candidates after filtering', 'Кандидатов после отбора');
      parts.push(label + ' · ' + stage.candidate_count);
    }
    if (stage.stage === 'native' && Array.isArray(stage.candidate_handles)) {
      const handles = stage.candidate_handles.slice(0, 10).filter(name =>
        typeof name === 'string' && /^[a-z][a-z0-9_]{4,31}$/.test(name) && !reservedTelegramNames.has(name));
      if (handles.length) parts.push(tr('New public communities found', 'Новые публичные сообщества')
        + ' · ' + handles.map(name => '@' + name).join(', '));
    }
    const links = linkDiagnostics(stage);
    if (!links && isCount(stage.linked_community_count) && stage.linked_community_count > 0)
      parts.push(tr('New community links found', 'Найдено новых ссылок на сообщества') + ' · ' + stage.linked_community_count);
    return parts.map(part => `<small>${escapeHtml(part)}</small>`).join('') + links;
  };

  const webKinds = () => ({
    CHANNEL: tr('Channels', 'Каналы'), GROUP: tr('Groups', 'Группы'), POSTS: tr('Posts', 'Публикации'),
    RELATED: tr('Related topics', 'Смежные темы'), WEB: tr('Other sites', 'Другие сайты'),
  });

  const validReserve = size => isCount(size) && size <= 50;

  // The current plan describes eligibility, even if no worker has made a request yet.
  const webPlan = (plan, now) => {
    if (typeof plan?.collection !== 'string' || typeof plan.verification !== 'string') return '';
    const gates = {
      DISABLED: tr('Web search is off', 'Веб-поиск выключен'),
      PAUSED: tr('On hold', 'На паузе'),
      AWAITING_SCAN: tr('Waiting for a Telegram scan', 'Ждём проверки площадок в Telegram'),
      STALE_SCAN: tr('The last Telegram scan is out of date', 'Данные прошлой проверки Telegram устарели'),
      UNAVAILABLE: tr('Could not confirm eligibility', 'Не удалось подтвердить условия запуска'),
    };
    const wait = value => {
      const stamp = typeof value === 'string' && statusTime(value);
      if (stamp && Date.parse(value) <= now) return tr('Recorded wait ended', 'Указанный срок ожидания истёк');
      return stamp ? tr('Eligible after ', 'Возможно после ') + stamp : tr('Waiting for the next window', 'Ждём следующего окна');
    };
    const collection = {
      ...gates,
      ENOUGH_TARGETS: tr('Enough targets in the selected formats', 'Площадок выбранных форматов достаточно'),
      RESERVE_FULL: tr('The address reserve is full', 'Резерв адресов заполнен'),
      WAITING: wait(plan.collection_after),
      NO_QUERY: tr('No suitable search terms', 'Нет подходящей поисковой фразы'),
      QUEUED: tr('Eligible for the next search turn', 'Проект может участвовать в следующем поиске'),
    };
    const verification = {
      ...gates,
      ENOUGH_TARGETS: tr('On hold. Enough targets for the day', 'Отложена. Площадок на день достаточно'),
      RESERVE_EMPTY: tr('No addresses in reserve', 'В резерве нет адресов'),
      WAITING: wait(plan.verification_after),
      PENDING_CHECKS: tr('Waiting for earlier checks to finish', 'Ждём завершения предыдущих проверок'),
      QUEUED: tr('Addresses can be sent for verification', 'Адреса можно передать на проверку'),
    };
    if (!Object.hasOwn(collection, plan.collection) || !Object.hasOwn(verification, plan.verification)) return '';
    const formats = ['CHANNEL', 'GROUP'].filter(kind => Array.isArray(plan.formats) && plan.formats.includes(kind));
    const kinds = webKinds();
    const focus = formats.length ? ' · ' + formats.map(kind => kinds[kind]).join(', ') : '';
    const stock = [];
    if (isCount(plan.channels)) stock.push(kinds.CHANNEL + ' ' + plan.channels);
    if (isCount(plan.groups)) stock.push(kinds.GROUP + ' ' + plan.groups);
    const facts = [];
    if (stock.length) facts.push(tr('Targets including drafts awaiting approval', 'Запас с учётом черновиков на согласовании') + ' · ' + stock.join(' · '));
    if (isCount(plan.daily) && plan.daily > 0) facts.push(tr('Daily publication limit', 'Лимит публикаций в день') + ' ' + plan.daily);
    const balance = validReserve(plan.reserve_size)
      ? tr('In reserve now', 'Сейчас в резерве') + ' · ' + plan.reserve_size + ' / 50' : '';
    const line = (title, reason) => `<p><b>${title}</b> · ${escapeHtml(reason)}</p>`;
    const steps = plan.collection === plan.verification && Object.hasOwn(gates, plan.collection)
      ? line(tr('Collection and verification', 'Сбор и передача на проверку'), gates[plan.collection])
      : line(tr('Collect addresses', 'Сбор адресов') + focus, collection[plan.collection])
        + line(tr('Transfer for Telegram checks', 'Передача на проверку в Telegram'), verification[plan.verification]);
    return `<div data-searxng-plan data-i18n-ignore class="tg-discovery-row">
      <div class="tg-discovery-row-head"><b>SearXNG · ${tr('Current plan', 'Текущий план')}</b><span>${balance}</span></div>
      ${steps}${facts.length ? `<small>${escapeHtml(facts.join(' · '))}</small>` : ''}</div>`;
  };

  const webSummary = (summary, plan) => {
    if (!summary) return '';
    const size = summary.reserve_size;
    const label = plan ? tr('Last recorded reserve', 'В резерве по последним данным') : tr('In reserve now', 'Сейчас в резерве');
    const balance = !validReserve(plan?.reserve_size) && validReserve(size) ? label + ' · ' + size + ' / 50' : '';
    const start = statusTime(summary.stats_since);
    const rows = start && Object.entries(webKinds()).map(([kind,label]) => {
      const record = summary.stats?.[kind];
      if (!record) return '';
      const {attempts, completed, errors, reserved, released} = record;
      if (![attempts, completed, errors, reserved, released].every(isCount) || !attempts
          || attempts !== completed + errors || released > reserved || reserved > completed * 20) return '';
      const failed = errors ? '<small>' + tr('Incomplete', 'Не завершено') + ' · ' + errors + '</small>' : '';
      return `<tr><th scope="row">${label}</th><td>${completed} / ${attempts}${failed}</td>
        <td>${completed ? reserved : '—'}</td><td>${completed ? released : '—'}</td></tr>`;
    }).join('');
    if (!balance && !rows) return '';
    const table = rows ? `<small>${tr('Since ', 'С ')}${escapeHtml(start)}</small>
      <table class="results-performance-table" aria-label="${tr('SearXNG activity by search type', 'Результаты SearXNG по типу поиска')}">
      <thead><tr><th scope="col">${tr('Search type','Тип поиска')}</th><th scope="col">${tr('Results / attempts','Ответы / попытки')}</th>
      <th scope="col">${tr('Saved','В резерв')}</th><th scope="col">${tr('Queued','На проверку')}</th></tr></thead>
      <tbody>${rows}</tbody></table>
      <small>${tr('Saved addresses wait in reserve until Telegram checks are needed.', 'Сохранённые адреса ждут в резерве. Partizan передаёт их на проверку в Telegram по мере необходимости.')}</small>` : '';
    return `<div data-searxng-summary data-i18n-ignore class="tg-discovery-row"><div class="tg-discovery-row-head">
      <b>SearXNG</b><span>${balance}</span></div>${table}</div>`;
  };

  const webOutcomes = () => ({
      RESERVED: tr('New addresses saved for later checks', 'Новые адреса сохранены в резерв'),
      RELEASED: tr('Addresses from reserve queued for Telegram checks', 'Адреса из резерва переданы на проверку в Telegram'),
      RESERVE_FULL: tr('The address reserve is full', 'Резерв адресов заполнен'),
      SUFFICIENT: tr('Enough targets available', 'Доступных площадок пока достаточно'),
      WRONG_TURN: tr('Waiting for the next turn', 'Проект ждёт своей очереди'),
      ENGINE_BLOCKED: tr('The search engine denied access', 'Поисковая система ограничила доступ'),
      ENGINE_RATE_LIMITED: tr('The search engine imposed a rate limit', 'Поисковая система ограничила частоту запросов'),
      STAGED_UNVERIFIED: tr('New addresses queued for Telegram checks', 'Новые адреса ждут проверки в Telegram'),
      NO_NEW_COMMUNITIES: tr('No new eligible addresses', 'Новых адресов для проверки нет'),
      NO_PUBLIC_LINKS: tr('No public Telegram links found', 'Публичных ссылок Telegram не найдено'),
      NOT_DUE: tr('Waiting for the next search window', 'Ещё не наступил срок запроса'),
      ALREADY_CLAIMED: tr('Another search reserved this attempt', 'Попытка уже занята другим поиском'),
      NO_QUERY: tr('No suitable search terms', 'Нет подходящей поисковой фразы'),
      BLOCKED: tr('Access denied', 'Доступ запрещён'),
      RATE_LIMITED: tr('Search rate limit reached', 'Достигнут лимит запросов'),
      TIMEOUT: tr('Search timed out', 'Время ожидания ответа истекло'),
      UNAVAILABLE: tr('Search service unavailable', 'Сервис поиска недоступен'),
      ENGINE_UNAVAILABLE: tr('Search engine unavailable', 'Поисковая система недоступна'),
      INVALID_RESPONSE: tr('Could not read search results', 'Не удалось прочитать результаты'),
      RESPONSE_TOO_LARGE: tr('Search response too large', 'Размер ответа превысил лимит'),
      STALE_SCOPE: tr('Search conditions changed', 'Условия поиска изменились'),
  });

  const webFacts = info => {
    if (!info || typeof info.attempted !== 'boolean' || typeof info.status !== 'string') return '';
    const stamp = statusTime(info.recorded_at);
    const outcomes = webOutcomes();
    if (!stamp || !Object.hasOwn(outcomes, info.status)) return '';
    const source = [];
    const kinds = webKinds();
    if (info.attempted) {
      if (!['duckduckgo', 'bing'].includes(info.engine) || !['ru', 'en'].includes(info.language)
          || !['CHANNEL', 'GROUP'].includes(info.surface)
          || (info.query_kind !== undefined && !Object.hasOwn(kinds, info.query_kind))) return '';
      source.push(info.engine === 'bing' ? 'Bing' : 'DuckDuckGo', info.language.toUpperCase(), kinds[info.surface]);
      if (info.query_kind && info.query_kind !== info.surface) source.push(kinds[info.query_kind]);
    }
    const parts = [];
    const completed = ['STAGED_UNVERIFIED','RESERVED','NO_NEW_COMMUNITIES','NO_PUBLIC_LINKS'].includes(info.status);
    const released = info.status === 'RELEASED';
    const size = info.reserve_size, added = info.staged_count;
    if (completed) {
      const found = info.found_count;
      if (!info.attempted || !isCount(found) || found > 20 || (info.status === 'NO_PUBLIC_LINKS') !== (found === 0)) return '';
      parts.push(tr('Public addresses found', 'Найдено публичных адресов') + ' · ' + found);
      if (info.query_kind) {
        const reserved = info.reserved_count;
        if (!isCount(reserved) || !isCount(size) || size > 50 || reserved > Math.min(size, found)
            || (info.status === 'RESERVED') !== (reserved > 0) || info.status === 'STAGED_UNVERIFIED') return '';
        parts.push(tr('Added to reserve', 'Добавлено в резерв') + ' · ' + reserved);
      } else {
        if (!isCount(added) || added > Math.min(3, found) || (info.status === 'STAGED_UNVERIFIED') !== (added > 0)
            || info.status === 'RESERVED') return '';
        parts.push(tr('Queued for verification', 'Добавлено для проверки') + ' · ' + added);
      }
    } else if (released) {
      if (info.attempted || !isCount(added) || !added || added > 3 || !isCount(size) || size + added > 50) return '';
      parts.push(tr('Queued for verification', 'Добавлено для проверки') + ' · ' + added,
        tr('Remaining at that time', 'Осталось на тот момент') + ' · ' + size);
    }
    return {stamp, source, completed, released, counts:parts, outcome:outcomes[info.status]};
  };

  const webCheck = (info, now, shown) => {
    const facts = webFacts(info);
    if (!facts) return '';
    // One worker pass can release previously saved addresses and make a new search at the same time.
    const event = info.recorded_at + '/' + (info.attempted ? 'request' : info.status);
    if (shown.has(event)) return '';
    const {stamp, source, completed, released, counts, outcome} = facts;
    const parts = [stamp, ...source, ...counts];
    const retry = statusTime(info.engine_retry_at);
    if (retry && info.attempted && info.status.startsWith('ENGINE_') && Date.parse(info.engine_retry_at) > now)
      parts.push(tr('Engine paused until ', 'Пауза поисковой системы до ') + retry);
    const next = statusTime(info.next_attempt_at);
    if (next && Date.parse(info.next_attempt_at) > now)
      parts.push(tr('Next request possible after ', 'Следующий запрос возможен после ') + next);
    const label = completed ? tr('Search completed', 'Поиск выполнен')
      : released ? tr('From reserve', 'Из резерва')
      : info.attempted ? tr('Request attempted', 'Попытка запроса') : tr('No request', 'Запрос не отправляли');
    shown.add(event);
    return `<div data-searxng data-i18n-ignore class="tg-discovery-row">
      <div class="tg-discovery-row-head"><b>SearXNG</b><span class="${!completed && info.attempted ? 'tg-discovery-warn' : ''}">${label}</span></div>
      <p>${escapeHtml(outcome)}</p><small>${escapeHtml(parts.join(' · '))}</small></div>`;
  };

  const webReasons = {
    RESERVED: ['Added to reserve', 'Добавлено в резерв'],
    KNOWN: ['Already in the registry', 'Уже в базе'],
    RESTRICTED: ['Restricted community', 'Действует ограничение на сообщество'],
    IN_RESERVE: ['Already in reserve', 'Уже в резерве'],
    RESERVE_FULL: ['Reserve full', 'Резерв заполнен'],
    DUPLICATE: ['Repeated address', 'Повтор адреса'],
    LIMIT: ['Search limit reached', 'Достигнут лимит отбора'],
    PRIVATE: ['Private link or invite', 'Закрытая ссылка или приглашение'],
    BOT: ['Bot link', 'Ссылка на бота'],
    SERVICE: ['Service page', 'Служебная страница'],
    INVALID: ['Unsupported address', 'Неподдерживаемый адрес'],
    NOT_TELEGRAM: ['Outside Telegram', 'Ссылка за пределами Telegram'],
    NO_PUBLIC_LINK: ['No public Telegram link in the snippet', 'В описании нет публичной ссылки Telegram'],
  };
  const webErrors = {
    CAPTCHA: ['CAPTCHA', 'CAPTCHA'], DENIED: ['Access denied', 'Доступ запрещён'],
    RATE_LIMIT: ['Rate limit', 'Ограничение частоты'], TIMEOUT: ['Timeout', 'Таймаут'],
    OTHER: ['Other engine error', 'Другая ошибка поисковика'],
  };
  const webResultRow = (row, count) => {
    if (!isCount(row?.rank) || !row.rank || row.rank > Math.min(count, 100)) return '';
    const reason = targetLabel(webReasons, row.reason, '');
    if (!reason) return '';
    // Only canonical public destinations are displayed. Never open a result or render raw snippets.
    const match = typeof row.url === 'string' && /^https:\/\/t\.me\/(?:s\/)?([a-z][a-z0-9_]{4,31})(?:\/[1-9][0-9]{0,14})?$/.exec(row.url);
    const address = match && !reservedTelegramNames.has(match[1]) && !/bot$|__|_$|^(?:oauth|auction)$/.test(match[1])
      && ['RESERVED','KNOWN','RESTRICTED','IN_RESERVE','RESERVE_FULL','DUPLICATE','LIMIT'].includes(row.reason)
      ? `<code>${escapeHtml(row.url)}</code> · ` : '';
    return `<li>#${row.rank} · ${address}${reason}</li>`;
  };

  const webPhrase = /^(?:site:t\.me(?:\/s\/)? "[A-Za-zА-Яа-яЁё0-9 ]{1,100}"(?: [A-Za-zА-Яа-яЁё]+)?|"[A-Za-zА-Яа-яЁё0-9 ]{1,100}" "(?:наш телеграм|чат участников|telegram community|telegram group)")$/;
  const webAttemptBody = (info, facts) => {
    const {query, http_status:http, result_count:count} = info;
    const phrase = typeof query === 'string' && query.length <= 150 && webPhrase.test(query)
      ? `<code>${escapeHtml(query)}</code>` : tr('Query unavailable', 'Текст запроса недоступен');
    const status = [info.status];
    if (isCount(http) && http >= 100 && http <= 599) status.push('SearXNG HTTP ' + http);
    const engine = info.status.startsWith('ENGINE_');
    const detail = engine && targetLabel(webErrors, info.detail, '');
    if (detail) status.push(facts.source[0] + ' · ' + detail);
    let html = `<p>${tr('Query', 'Запрос')} · ${phrase}</p><small>${escapeHtml(status.join(' · '))}</small>`;
    const timing = (title, value) => {
      if (typeof value === 'string' && Date.parse(value) > Date.parse(info.started_at))
        html += `<small>${title} ${escapeHtml(statusTime(value))}</small>`;
    };
    if (engine) timing(tr('Engine pause until', 'Пауза поисковика до'), info.engine_retry_at);
    else if (!facts.completed) timing(tr('SearXNG service pause until', 'Пауза всего сервиса SearXNG до'), info.service_retry_at);
    timing(tr('Earliest next attempt at the time ·', 'На тот момент повтор был возможен с'), info.next_attempt_at);
    if (!facts.completed) return html;
    const valid = isCount(count) && (count > 0 || info.found_count === 0);
    const raw = valid ? tr('Results before filtering', 'Результатов до отбора') + ' · ' + count
      : tr('Original result count unavailable', 'Число результатов до отбора неизвестно');
    html += `<p>${[raw, ...facts.counts].join(' · ')}</p>`;
    if (!valid || count === 0) return html;
    const rows = Array.isArray(info.rows) ? info.rows.slice(0, 100).map(row => webResultRow(row, count)).join('') : '';
    if (!rows) return html + `<small>${tr('Result details unavailable', 'Подробности выдачи недоступны')}</small>`;
    if (info.truncated || count > 100 || info.rows.length > 100)
      html += `<small>${tr('Only part of the results is shown.', 'Показана только часть выдачи.')}</small>`;
    return html + `<ul>${rows}</ul>`;
  };

  const webHistory = (list, entries, now) => {
    if (!Array.isArray(entries) || !entries.length) return null;
    const previous = list.querySelector('[data-searxng-history]');
    const history = document.createElement('details');
    history.className = 'tg-discovery-row';
    history.dataset.i18nIgnore = '';
    history.dataset.searxngHistory = currentProjectId();
    const same = previous && previous.dataset.searxngHistory === history.dataset.searxngHistory;
    const opened = new Set(same ? [...previous.querySelectorAll('details[open]')].map(el => el.dataset.searxngAttempt) : []);
    const seen = new Set();
    for (const item of entries.slice(0, 32)) {
      if (item?.attempted !== true || typeof item.query_kind !== 'string'
          || typeof item.started_at !== 'string' || typeof item.recorded_at !== 'string') continue;
      const start = Date.parse(item.started_at), end = Date.parse(item.recorded_at);
      if (!(start <= end && end <= now) || seen.has(start)) continue;
      const facts = webFacts(item);
      if (!facts || (!facts.completed && !['BLOCKED','RATE_LIMITED','TIMEOUT','UNAVAILABLE','INVALID_RESPONSE',
        'ENGINE_UNAVAILABLE','ENGINE_RATE_LIMITED','ENGINE_BLOCKED','RESPONSE_TOO_LARGE','STALE_SCOPE'].includes(item.status))) continue;
      seen.add(start);
      const attempt = document.createElement('details');
      attempt.dataset.searxngAttempt = String(start);
      const title = [statusTime(item.started_at), ...facts.source].join(' · ');
      attempt.innerHTML = `<summary>${escapeHtml(title)}<span class="${facts.completed ? '' : 'tg-discovery-warn'}">${escapeHtml(facts.outcome)}</span></summary>`;
      // Loading Activity should not create thousands of hidden result nodes.
      const reveal = () => {
        if (attempt.open && attempt.childElementCount === 1) attempt.insertAdjacentHTML('beforeend', webAttemptBody(item, facts));
      };
      attempt.addEventListener('toggle', reveal);
      if (opened.has(attempt.dataset.searxngAttempt)) { attempt.open = true; reveal(); }
      history.append(attempt);
    }
    if (!seen.size) return null;
    const title = tr('SearXNG request history', 'История запросов SearXNG');
    const note = tr('Up to 32 recent requests from the past 30 days. Telegram access is checked separately.',
      'До 32 последних запросов за 30 дней. Доступ в Telegram проверяется отдельно.');
    history.insertAdjacentHTML('afterbegin', `<summary>${title} · ${seen.size}</summary><small>${note}</small>`);
    history.open = Boolean(same && previous.open);
    return history;
  };

  const renderSources = (panel, data) => {
    const count = panel.querySelector('.live-opportunities-count');
    const list = panel.querySelector('.tg-discovery-list');
    const meta = panel.querySelector('.tg-discovery-meta');
    const rounds = Array.isArray(data?.latest_search?.rounds) ? data.latest_search.rounds : [];
    const latest = Array.isArray(data?.stages) ? data.stages : [];
    const server = Date.parse(data?.activity?.as_of);
    const now = Number.isFinite(server) ? server + Date.now() - activitySnapshot.receivedAt : Date.now();
    const plan = webPlan(data?.searxng_plan, now);
    const history = webHistory(list, data?.searxng_history, now);
    const shownWeb = new Set();
    const webRow = stages => webCheck(stages?.find(stage => stage.stage === 'registry')?.searxng, now, shownWeb);
    const rows = stages => stages.map((entry, index) => {
      const stage = {
        ...entry, label:entry.stage === 'paid' ? tr('Paid web search', 'Платный веб-поиск') : serviceCopy(entry.label),
        source:serviceCopy(entry.source), detail:serviceCopy(entry.detail),
      };
      const isWarning = ['FAILED_RETRYABLE', 'DEFERRED_RATE_LIMIT', 'BLOCKED', 'BUDGET_EXHAUSTED'].includes(stage.status);
      const query = !similarCheck(stage) && stage.search_query ? `<small data-i18n-ignore>${tr('Search','Запрос')} · ${escapeHtml(stage.search_query)}</small>` : '';
      const languages = searchLanguages(stage);
      const evidence = languages ? `<small data-stage-languages="${index}" data-i18n-ignore>${escapeHtml(languages)}</small>` : '';
      const source = stage.source ? `<small>${tr('Source','Источник')} · ${escapeHtml(stage.source)}</small>` : '';
      const next = statusTime(stage.next_attempt_at);
      const elapsed = Date.parse(stage.next_attempt_at) <= now;
      let timing = tr('Source may be checked after','Источник можно проверить после');
      if (stage.stage === 'catalog' && stage.catalog_wait === 'PARTIZAN_24H')
        timing = tr('Partizan checks once every 24 hours. Next check possible after', 'Partizan проверяет каталог раз в 24 часа. Следующая проверка возможна после');
      if (stage.stage === 'catalog' && stage.catalog_wait === 'RETRY_AFTER')
        timing = tr('TGStat requested a longer wait. Next check possible after', 'TGStat попросил подождать дольше суток. Следующая проверка возможна после');
      if (elapsed) timing = tr('Recorded wait ended','Указанный срок ожидания истёк');
      return `<div class="tg-discovery-row"><div class="tg-discovery-row-head"><b>${escapeHtml(stage.label)}</b><span class="${isWarning ? 'tg-discovery-warn' : ''}">${escapeHtml(discoveryStatus(stage.status))}</span></div><p>${escapeHtml(stage.detail || tr('No additional details','Других сведений нет'))}</p>${source}${query}${evidence}${stageCounts(stage)}${next ? `<small>${timing} ${escapeHtml(next)}</small>` : ''}</div>`;
    }).join('');
    // The last checkpoint can be a cooldown after a real query earlier in
    // the same search. Keep each pass separate, without summing duplicates.
    const passes = rounds.filter(round => Array.isArray(round?.stages) && round.stages.length);
    const samePass = latest.length && passes.some(round => round.started_at === data.last_run_at);
    const batches = passes.map((round, index) => ({
      title:tr('Completed search · Pass ', 'Завершённый поиск · Проход ') + (index + 1),
      started:round.started_at, stages:round.stages,
    }));
    if (latest.length && !samePass)
      batches.push({title:tr('Latest source check', 'Последняя проверка источников'), started:data.last_run_at, stages:latest});
    const lastQuery = data?.last_telegram_query;
    const queryStage = lastQuery?.stages?.find(stage => stage.stage === 'native' && stage.search_query);
    const supplemental = queryStage && lastQuery.started_at === data?.additional_community_search?.started_at;
    if (queryStage && !batches.some(batch => batch.started === lastQuery.started_at
        && batch.stages.some(stage => stage.stage === 'native' && stage.search_query === queryStage.search_query))) {
      batches.push({
        title:tr('Last recorded Telegram query attempt', 'Последняя сохранённая попытка запроса в Telegram')
          + (supplemental ? tr(' · Additional search',' · Дополнительный поиск') : ''),
        started:lastQuery.started_at, stages:[queryStage], queryOnly:true,
      });
    }
    const previous = data?.last_similar_channels;
    const similar = previous?.stages?.find(similarCheck);
    if (similar && !batches.some(batch => batch.started === previous.started_at && batch.stages.some(similarCheck))) {
      batches.push({
        title:tr('Last similar channel check', 'Последняя проверка похожих каналов'),
        started:previous.started_at, stages:[similar], similarOnly:true,
      });
    }
    const extra = data?.additional_community_search;
    const extraTime = statusTime(extra?.started_at);
    const extraLinks = extraTime && Array.isArray(extra.stages)
      ? linkDiagnostics(extra.stages.find(stage => stage?.stage === 'registry')) : '';
    const showHeadings = batches.length > 1 || Boolean(extraLinks) || batches[0]?.queryOnly || batches[0]?.similarOnly;
    if (!batches.length) {
      count.textContent = data?.additional_community_search ? tr('No target check yet','Проверок пока нет') : tr('Not started','Не запущено');
      const empty = data?.additional_community_search
        ? tr('The additional community search is shown above. No target check has been recorded.',
            'Дополнительный поиск сообществ показан выше. Сведений о проверке площадок пока нет.')
        : tr('No Telegram discovery run recorded for this project yet. Partizan will show each source as research proceeds.',
            'Поиска в Telegram по этому проекту ещё не было. Источники появятся по мере проверки.');
      list.innerHTML = `<div class="live-opportunities-empty">${empty}</div>`;
    } else {
      count.textContent = batches[0].queryOnly ? tr('Saved query','Сохранённый запрос')
        : batches[0].similarOnly ? tr('Saved check','Сохранённая проверка')
        : data?.last_run_complete || !latest.length
          ? tr('Saved run completed','Проход завершён') : tr('Saved run incomplete','Проход не завершён');
      list.innerHTML = batches.map(batch => {
        const stamp = statusTime(batch.started);
        const heading = showHeadings ? `<strong>${batch.title} · ${escapeHtml(stamp)}</strong>` : '';
        return heading + rows(batch.stages) + webRow(batch.stages);
      }).join('');
    }
    if (extraLinks) {
      const title = tr('Additional community search', 'Дополнительный поиск сообществ');
      list.insertAdjacentHTML('beforeend', `<strong>${title} · ${escapeHtml(extraTime)}</strong><div class="tg-discovery-row">${extraLinks}</div>`);
    }
    const additionalWeb = Array.isArray(extra?.stages) ? webRow(extra.stages) : '';
    const lastWeb = data?.last_searxng?.attempted ? webCheck(data.last_searxng, now, shownWeb) : '';
    const summary = webSummary(data?.searxng_summary, plan && data.searxng_plan);
    const release = data?.searxng_summary?.last_release;
    const lastRelease = release?.status === 'RELEASED' ? webCheck(release, now, shownWeb) : '';
    if (plan || history || additionalWeb || lastWeb || lastRelease || summary) {
      if (!batches.length && !extraLinks) {
        count.textContent = tr('Web search', 'Веб-поиск');
        list.replaceChildren();
      }
      const title = tr('Last SearXNG request', 'Последний запрос в SearXNG');
      if (history) list.prepend(history);
      if (plan) list.insertAdjacentHTML('afterbegin', plan);
      list.insertAdjacentHTML('beforeend', additionalWeb + (lastWeb ? `<strong>${title}</strong>${lastWeb}` : '') + lastRelease + summary);
    }
    const lastRun = batches.length === 1 && !showHeadings ? statusTime(batches[0].started) : '';
    meta.textContent = lastRun ? tr('Saved run started · ','Начало прохода · ') + lastRun : '';
  };

  const freshnessLabel = (value) => ({
    NEW: 'Recently saved', FRESH: 'Fresh', EXPIRING_SOON: 'Expires soon', STALE: 'Stale',
  })[value] || value;

  const publishabilityLabel = (value) => ({
    READY: 'Ready to publish',
    JOIN_REQUIRED: 'Need to join group',
    NO_WRITE_ACCESS: 'No write access',
    NO_DISCUSSION: 'No discussion thread',
    PRECHECK_FAILED: 'Access check failed',
    JOIN_FAILED: 'Could not join group',
    NEEDS_REVIEW: 'Needs review',
    MANUAL: 'Manual action',
    UNKNOWN: 'Access not checked',
  })[value] || value;

  const badgeClass = (value) => {
    if (value === 'READY') return 'ready';
    if (['JOIN_REQUIRED', 'NO_WRITE_ACCESS', 'PRECHECK_FAILED', 'JOIN_FAILED'].includes(value)) return 'warn';
    return '';
  };

  const formatDate = (value) => {
    if (!value) return '';
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return '';
    return parsed.toLocaleDateString(tr('en-GB','ru-RU'), { timeZone:'Europe/Moscow', month:'short', day:'numeric' });
  };

  const scorePill = (label, value) => {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return '';
    return `<span class="research-score"><b>${escapeHtml(label)}</b> ${escapeHtml(Math.round(numeric))}</span>`;
  };

  const participantSummary = (item) => {
    const observed = Number(item.observed_participant_count);
    const matched = Number(item.matched_participant_count);
    const messages = Number(item.matched_message_count);
    const repeated = Number(item.repeat_participant_count);
    if (!Number.isFinite(observed) || !Number.isFinite(matched) || matched <= 0) return '';
    const details = [`${matched} relevant participant${matched === 1 ? '' : 's'}`];
    if (Number.isFinite(messages) && messages > 0) {
      details.push(`${messages} matched message${messages === 1 ? '' : 's'}`);
    }
    if (Number.isFinite(repeated) && repeated > 0) {
      details.push(`${repeated} repeat participant${repeated === 1 ? '' : 's'}`);
    }
    const checked = formatDate(item.participant_evidence_checked_at);
    return `<div class="research-audience-evidence"><b>Observed audience</b> · ${escapeHtml(details.join(' · '))}${checked ? ` · checked ${escapeHtml(checked)}` : ''}</div>`;
  };

  const publicRationale = value => /observed audience evidence|confidence=|fit=|intent_hits=/i.test(value || '')
    ? 'A readable audience-fit explanation is not available in this saved record. Review the saved community assessment before choosing a publication target.' : value;
  const card = (item, stale = false) => {
    const expires = statusTime(item.expires_at);
    const checked = statusTime(item.last_checked_at);
    const telegram = item.platform === 'TELEGRAM';
    const groupMessage = telegram && item.kind === 'STANDALONE_POST';
    const kind = telegram ? ({
      STANDALONE_POST:tr('Group message','Сообщение в группу'),
      COMMENT:tr('Channel comment','Комментарий к посту канала'),
      REPLY:tr('Group reply','Ответ в группе'),
    })[item.kind] || item.kind : item.kind;
    const meta = [telegram ? 'Telegram' : item.platform, kind,
      expires && tr('Useful until ', 'Срок актуальности до ') + expires,
      checked && tr('Checked ', 'Проверено ') + checked,
    ].filter(Boolean).join(' · ');
    const key = escapeHtml(item.opportunity_id || JSON.stringify([item.platform, item.kind, item.url]));
    const savedAccess = item.platform === 'TELEGRAM' && item.publishability === 'READY';
    const accessLabel = savedAccess ? 'Write access was confirmed' : publishabilityLabel(item.publishability);
    const skipAccessBoilerplate = savedAccess && /^Preflight this (?:Telegram community before drafting a standalone post|latest unblocked Telegram surface before drafting content)\.$/i.test(item.recommended_action ?? '');
    const recommendation = skipAccessBoilerplate ? '' : item.recommended_action;
    const accessDetail = savedAccess && /^Telegram publisher preflight: READY(?:\s*\([^)]*\))?$/i.test(item.publishability_detail ?? '')
      ? 'This saved check confirms neither a draft nor permission to send.' : item.publishability_detail;
    const title = telegram ? String(item.title ?? '').replace(/ — (?:community post surface|latest participation surface|fresh Telegram thread)$/, '') : item.title;
    const rationale = publicRationale(item.rationale);
    const details = [
      rationale ? `<p>${escapeHtml(rationale)}</p>` : '',
      recommendation ? `<div class="live-opportunity-action"><b data-ui-copy>Partizan recommends</b><p>${escapeHtml(serviceCopy(recommendation))}</p></div>` : '',
      accessDetail ? `<p>${escapeHtml(serviceCopy(accessDetail))}</p>` : '',
    ].join('');
    return `<article class="live-opportunity${stale ? ' live-opportunity-stale' : ''}" data-saved-target="${key}">
      <div class="live-opportunity-top"><strong>${escapeHtml(title)}</strong><div class="live-opportunity-badges"><span class="live-opportunity-badge">${escapeHtml(freshnessLabel(item.freshness))}</span><span class="live-opportunity-badge ${badgeClass(item.publishability)}">${escapeHtml(accessLabel)}</span>${item.status === 'PUBLISHED' ? '<span class="live-opportunity-badge ready">Published</span>' : ''}</div></div>
      <div class="live-opportunity-meta">${escapeHtml(meta)}</div>
      <div class="live-opportunity-links"><a href="${escapeHtml(item.url)}" target="_blank" rel="noopener noreferrer">${groupMessage ? 'Open group' : 'Open target'} ↗</a></div>
      ${details ? `<details data-saved-detail="check"><summary data-i18n="Подробности проверки">Check details</summary>${details}</details>` : ''}
      ${item.suggested_content ? `<details data-saved-detail="draft"><summary>Draft Partizan would review before publishing</summary><pre>${escapeHtml(item.suggested_content)}</pre></details>` : ''}
    </article>`;
  };

  // The server matches Telegram cards to the current confirmed registry snapshot
  // and applies account restrictions. This list shows checks, never send permissions.
  const activeTarget = item => {
    if (item.platform !== 'TELEGRAM')
      return item.freshness !== 'STALE' && !['DISMISSED', 'STALE'].includes(item.status);
    if (item.status !== 'ACTIVE' || item.publishability !== 'READY'
        || !['NEW','FRESH','EXPIRING_SOON'].includes(item.freshness)) return false;
    if (item.kind === 'STANDALONE_POST') return /^https:\/\/(?:t\.me|telegram\.me)\/[A-Za-z0-9_]{5,32}\/?$/i.test(item.url);
    return ['COMMENT','REPLY'].includes(item.kind)
      && /^https:\/\/(?:t\.me|telegram\.me)\/[A-Za-z0-9_]{5,32}\/[1-9]\d*\/?$/i.test(item.url);
  };

  const researchCard = (item) => {
    const checked = formatDate(item.source_checked_at);
    const members = Number.isFinite(Number(item.member_count)) ? Number(item.member_count).toLocaleString() : '';
    const blocked = item.write_access === 'NO_WRITE_ACCESS';
    const scores = [
      scorePill('Audience fit', item.audience_fit),
      scorePill('Context fit', item.context_fit),
      scorePill('Actionability', item.actionability_score),
      scorePill('Confidence', item.confidence_score),
    ].filter(Boolean).join('');
    const participants = participantSummary(item);
    return `<article class="live-opportunity">
      <div class="live-opportunity-top"><strong>${escapeHtml(item.title)}</strong><div class="live-opportunity-badges"><span class="live-opportunity-badge">Research only</span>${item.exploration_candidate ? '<span class="live-opportunity-badge ready">Adjacent exploration</span>' : ''}${blocked ? '<span class="live-opportunity-badge warn">No write access</span>' : ''}</div></div>
      <div class="live-opportunity-meta">TELEGRAM${members ? ` · ${escapeHtml(members)} members` : ''}${checked ? ` · checked ${escapeHtml(checked)}` : ''}</div>
      ${scores && !document.body.classList.contains('workspace-v3') ? `<div class="research-score-row">${scores}</div>` : ''}
      ${participants}
      <div class="live-opportunity-links"><a href="${escapeHtml(item.community_url)}" target="_blank" rel="noopener noreferrer">Open community ↗</a></div>
      ${item.rationale || item.write_access_detail ? `<details><summary data-i18n="Подробности исследования">Research details</summary>
        ${item.rationale ? `<p>${escapeHtml(publicRationale(item.rationale))}</p>` : ''}
        ${item.write_access_detail ? `<div class="research-community-note">${escapeHtml(item.write_access_detail)}</div>` : ''}
      </details>` : ''}
    </article>`;
  };

  const render = items => {
    const panel = ensurePanel();
    if (!panel) return;
    const list = panel.querySelector('.live-opportunities-list');
    const count = panel.querySelector('.live-opportunities-count');
    const active = items.filter(activeTarget);
    const history = items.filter(item => !activeTarget(item));
    const projectId = currentProjectId();
    const sameProject = targetsSnapshot?.projectId === projectId;
    const markup = !items.length
      ? '<div class="live-opportunities-empty" data-ui-copy>No live opportunities yet. New operational discoveries will appear here automatically.</div>'
      : active.map(item => card(item)).join('')
        + (history.length ? `<details class="live-opportunities-history" data-saved-detail="history"><summary>Historical snapshots · ${history.length}</summary><div class="live-opportunities-list">${history.map(item => card(item, true)).join('')}</div></details>` : '');
    if (sameProject && targetsSnapshot.markup === markup) return;
    const key = node => JSON.stringify([node.closest('[data-saved-target]')?.dataset.savedTarget, node.dataset.savedDetail]);
    const expanded = new Set(sameProject ? Array.from(list.querySelectorAll('details[open]'), key) : []);
    const focused = sameProject && list.contains(document.activeElement) ? document.activeElement : null;
    const focusKey = focused?.matches('summary') ? key(focused.parentElement) : null;
    count.textContent = active.length ? `${active.length} active` : 'No active';
    list.innerHTML = markup;
    targetsSnapshot = {projectId, items, markup};
    for (const node of list.querySelectorAll('details[data-saved-detail]')) {
      if (expanded.has(key(node))) node.open = true;
      if (focusKey === key(node)) node.querySelector('summary')?.focus({preventScroll:true});
    }
  };

  const renderResearch = (items) => {
    const panel = ensureResearchPanel();
    if (!panel) return;
    const list = panel.querySelector('.live-opportunities-list');
    const count = panel.querySelector('.live-opportunities-count');
    count.textContent = items.length ? `${items.length} communities` : 'No leads';
    if (!items.length) {
      list.innerHTML = '<div class="live-opportunities-empty">No research-only communities yet. Partizan will keep mapping relevant audience surfaces.</div>';
      return;
    }
    list.innerHTML = items.slice(0, 10).map((item) => researchCard(item)).join('');
  };

  const safeTelegramLink = (value, label) => {
    try {
      const url = new URL(value);
      if (url.protocol !== 'https:' || url.hostname !== 't.me' || !/^\/[A-Za-z0-9_]{5,32}(?:\/\d+)?$/.test(url.pathname)) return '';
      return `<a href="${escapeHtml(url.href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label || url.host + url.pathname)}</a>`;
    } catch (_) { return ''; }
  };

  const ensureCommunitiesPanel = () => {
    let panel = document.getElementById(COMMUNITIES_PANEL_ID);
    if (panel) return panel;
    const activity = activityPanel();
    if (!activity) return null;
    panel = document.createElement('section');
    panel.id = COMMUNITIES_PANEL_ID;
    panel.className = 'live-opportunities-panel tg-communities-panel';
    panel.dataset.designGroup = 'research';
    panel.innerHTML = '<header class="tg-community-header"><div><span class="eyebrow">Telegram</span><h2>Communities</h2><p>Where Partizan can find your audience.</p></div><span class="tg-community-run-state">Saved registry</span></header><div class="tg-community-tabs" role="tablist" aria-label="Telegram community sources"><button type="button" role="tab" id="tg-saved-tab" aria-controls="tg-saved-list" aria-selected="true" data-community-tab="saved">Saved communities</button><button type="button" role="tab" id="tg-excluded-tab" aria-controls="tg-excluded-list" aria-selected="false" data-community-tab="excluded">Excluded</button></div><div id="tg-saved-list" role="tabpanel" aria-labelledby="tg-saved-tab"></div><div id="tg-excluded-list" role="tabpanel" aria-labelledby="tg-excluded-tab" hidden></div>';
    panel.addEventListener('click', event => {
      const tab = event.target.closest('[data-community-tab]');
      if (!tab) return;
      communitiesTab = tab.dataset.communityTab;
      syncCommunitiesTabs();
    });
    activity.insertBefore(panel, activity.firstChild);
    return panel;
  };

  const syncCommunitiesTabs = () => {
    const panel = document.getElementById(COMMUNITIES_PANEL_ID);
    if (!panel) return;
    panel.querySelectorAll('[data-community-tab]').forEach(tab => {
      const active = tab.dataset.communityTab === communitiesTab;
      tab.setAttribute('aria-selected', String(active));
      document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
    });
  };

  const syncCommunitiesRunState = () => {
    const panel = document.getElementById(COMMUNITIES_PANEL_ID);
    if (!panel) return;
    const paused = document.getElementById('workspace')?.dataset.autopilotStatus === 'PAUSED';
    panel.querySelector('.tg-community-run-state').textContent = paused ? 'Search paused' : 'Saved registry';
    const note = panel.querySelector('.tg-community-footer');
    if (note) note.textContent = paused ? 'Saved posts stay visible while search is paused. Nothing is sent from this list.' : 'Nothing is sent from this list.';
  };
  window.addEventListener('partizan:workspace-ready', syncCommunitiesRunState);

  const communityCheckTime = (value, en, ru) => {
    const when = typeof value === 'string' && value ? new Date(value) : null;
    if (!when || !Number.isFinite(when.getTime())) return '';
    const options = {day:'numeric', month:'short', year:'numeric', hour:'2-digit', minute:'2-digit', timeZone:'Europe/Moscow'};
    const text = en + ' · ' + when.toLocaleString('en-GB', options) + ' MSK';
    const translation = ru + ' · ' + when.toLocaleString('ru-RU', options) + ' МСК';
    return `<small class="tg-community-note" data-i18n="${escapeHtml(translation)}">${escapeHtml(text)}</small>`;
  };

  const groupEvidence = item => {
    const members = isCount(item.member_count) ? item.member_count : null;
    const minimum = isCount(item.group_min_members) ? item.group_min_members : null;
    const days = isCount(item.group_activity_days) ? item.group_activity_days : null;
    const languages = {ru:['Russian','русский'], en:['English','английский'], uk:['Ukrainian','украинский']};
    const [en,ru] = Object.hasOwn(languages, item.group_language)
      ? languages[item.group_language] : ['unknown','не определён'];
    const reasons = {
      TOO_SMALL: minimum ? [`Fewer than ${minimum} members.`, `В группе меньше ${minimum} участников.`]
        : ['This group is too small.', 'В группе слишком мало участников.'],
      INACTIVE: days ? [`No meaningful messages in the last ${days} days.`, `За последние ${days} дней в группе нет содержательных сообщений.`]
        : ['No recent meaningful messages.', 'В группе давно нет содержательных сообщений.'],
      LANGUAGE_MISMATCH: ['The discussion language is outside the project selection.', 'Язык обсуждения не входит в выбранные языки проекта.'],
      SIZE_UNKNOWN: ['Waiting for a verified member count.', 'Ждём подтверждения числа участников.'],
      ACTIVITY_UNKNOWN: ['The last message date is unverified.', 'Дата последнего сообщения не подтверждена.'],
      LANGUAGE_UNKNOWN: ['More messages are needed to identify the discussion language.', 'Пока мало данных для определения языка обсуждения.'],
      RECHECK_REQUIRED: ['The group needs a fresh check.', 'Группу нужно проверить повторно.'],
    };
    const notes = [];
    if (item.group_suitability !== 'ELIGIBLE') {
      notes.push(Object.hasOwn(reasons, item.group_suitability) ? reasons[item.group_suitability] : reasons.RECHECK_REQUIRED);
      if (item.group_language_matches === false && item.group_suitability !== 'LANGUAGE_MISMATCH') notes.push(reasons.LANGUAGE_MISMATCH);
      notes.push(['Joining and messaging are on hold.', 'Пока не вступаем и не пишем.']);
    }
    const activity = communityCheckTime(item.last_activity_at, 'Last meaningful message', 'Последнее содержательное сообщение');
    const warning = notes.length ? `<p class="tg-community-warning" data-i18n="${escapeHtml(notes.map(n => n[1]).join(' '))}">${escapeHtml(notes.map(n => n[0]).join(' '))}</p>` : '';
    return `<small data-i18n="Участники · ${members ?? 'нет данных'} · Язык обсуждения · ${ru}">Members · ${members ?? 'unknown'} · Discussion language · ${en}</small>
      ${activity || '<small data-i18n="Последнее содержательное сообщение · нет данных">Last meaningful message · unknown</small>'}${warning}`;
  };

  const renderCommunities = (items) => {
    const panel = ensureCommunitiesPanel();
    if (!panel) return;
    panel.classList.remove('hidden');
    const paused = document.getElementById('workspace')?.dataset.autopilotStatus === 'PAUSED';
    panel.querySelector('.tg-community-run-state').textContent = paused ? 'Search paused' : 'Saved registry';
    const saved = items.filter(item => item.audience_decision !== 'REJECTED');
    const excluded = items.filter(item => item.audience_decision === 'REJECTED');
    const renderCommunity = item => {
      const confirmed = item.audience_decision === 'CONFIRMED';
      const group = item.group_suitability != null;
      const unsuitable = group && item.group_suitability !== 'ELIGIBLE';
      const checked = item.snapshot_state === 'CHECKED' && confirmed && !unsuitable;
      const sourceTime = communityCheckTime(item.last_checked_at, 'Last source check', 'Последняя проверка источника');
      const accessTime = communityCheckTime(item.write_access_checked_at, 'Last access check', 'Последняя проверка доступа');
      const language = sourceTime && ['ru', 'en', 'uk'].includes(item.last_message_language) ? item.last_message_language.toUpperCase() : '';
      const estimate = `<small data-i18n="Вероятный язык последнего сохранённого сообщения · ${language || 'не определён'}">Estimated language of the last saved message · ${language || 'unknown'}</small>`;
      const rejected = item.audience_decision === 'REJECTED';
      const explanation = !group && channelReason(item.channel_reason);
      const standalone = Boolean(item.standalone_target_url);
      const accessUnavailable = explanation || unsuitable || ['BLOCKED','RECHECK_REQUIRED','JOIN_REQUIRED'].includes(item.write_access_state)
        || (standalone && item.write_access_state !== 'READY');
      const target = accessUnavailable ? '' : standalone
        ? safeTelegramLink(item.standalone_target_url, 'Open group') : safeTelegramLink(item.last_post_url);
      const targetLabel = standalone ? 'Standalone group message' : checked ? 'Latest checked post' : 'Last saved post';
      const snapshotNote = standalone ? 'This group can be addressed without replying to a post.' : 'Saved post snapshot.';
      const accessLabel = ({BLOCKED:'Writing blocked', RECHECK_REQUIRED:'Access needs review', JOIN_REQUIRED:'Join needed', READY:'Saved access check'})[item.write_access_state] || 'Access not confirmed';
      const accessDetail = item.write_access_detail || 'Writing access for the connected account has not been confirmed.';
      const failure = item.write_access_state === 'RECHECK_REQUIRED'
        ? accessFailureLabel(item.write_access_failure, (en, ru) =>
          `<p class="tg-community-note" data-i18n="${escapeHtml(ru)}">${escapeHtml(en)}</p>`) : '';
      const access = explanation ? `<div class="tg-community-write-access" aria-label="Writing access">
        <strong data-i18n="Почему недоступен комментарий">Why commenting is unavailable</strong>
        <p class="tg-community-note" data-i18n="${escapeHtml(explanation[1])}">${escapeHtml(explanation[0])}</p>
        ${accessTime ? `<div>${accessTime}</div>` : ''}</div>`
        : `<div class="tg-community-write-access" aria-label="Writing access">
        <strong>${escapeHtml(accessLabel)}</strong>
        ${accessTime ? `<div>${accessTime}</div>` : ''}${failure}
        <p class="tg-community-note" data-service-copy>${escapeHtml(accessDetail)}</p></div>`;
      const status = rejected ? 'Excluded' : confirmed ? 'Audience confirmed' : 'Needs audience verification';
      const targetBlock = explanation || (group && !target) ? '' : `<span>${targetLabel}</span>
        <div data-ui-copy>${target || (accessUnavailable || language ? 'No current publishing target' : 'No saved public post')}</div>`;
      const details = rejected
        ? `<p class="tg-community-detail">${escapeHtml(item.decision_detail || 'Excluded from the working pool')}</p>
           <p class="tg-community-note">Not used for new targets or recurring audience checks.</p>`
        : `<div class="tg-community-post">${targetBlock}
             ${group ? groupEvidence(item) : ''}
             ${sourceTime || '<small data-i18n="Дата проверки источника не сохранена">Source check date not recorded</small>'}
             ${!group || (language && item.last_message_language !== item.group_language) ? estimate : ''}
             ${explanation || (group && !target) ? '' : !checked ? '<p class="tg-community-warning">Freshness not confirmed. This saved snapshot is not a current publishing target.</p>'
               : `<p class="tg-community-note">${snapshotNote} The connected account’s writing access is checked before analysis and drafting.</p>`}
           </div>${access}`;
      return `<article class="tg-community-card" data-community-id="${escapeHtml(item.community_id)}">
        <div class="tg-community-top"><div><strong>${escapeHtml(item.title)}</strong>
          <small>${safeTelegramLink(item.community_url, item.handle ? '@' + item.handle : 'Open community') || 'Saved private community'}</small>
        </div><span class="tg-community-status${confirmed ? ' is-confirmed' : ''}">${status}</span></div>
        ${details}</article>`;
    };
    document.getElementById('tg-saved-list').innerHTML = '<p class="tg-community-intro">Audience fit and permission to write are separate. Partizan checks the connected account’s access before analysing a post or preparing a comment.</p>' + (saved.map(renderCommunity).join('') || '<p class="live-opportunities-empty">No saved Telegram communities yet.</p>') + '<p class="tg-community-note tg-community-footer">Nothing is sent from this list.</p>';
    document.getElementById('tg-excluded-list').innerHTML = '<p class="tg-community-intro">Excluded communities are kept out of the working pool.</p>' + (excluded.map(renderCommunity).join('') || '<p class="live-opportunities-empty">No excluded communities.</p>');
    syncCommunitiesTabs();
    syncCommunitiesRunState();
    window.dispatchEvent(new CustomEvent('partizan:communities-rendered'));
  };

  const loadCommunities = async (projectId, generation) => {
    const panel = ensureCommunitiesPanel();
    if (!panel) return;
    try {
      const response = await fetch(`/customer/workspace/${encodeURIComponent(projectId)}/telegram-communities`, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
      if (generation !== loadGeneration || currentProjectId() !== projectId) return;
      if ([401, 403, 404].includes(response.status)) { panel.classList.add('hidden'); return; }
      if (!response.ok) throw new Error('unavailable');
      const payload = await response.json();
      if (generation !== loadGeneration || currentProjectId() !== projectId) return;
      renderCommunities(Array.isArray(payload) ? payload : []);
    } catch (_) {
      if (generation !== loadGeneration || currentProjectId() !== projectId) return;
      renderCommunities([]);
      document.getElementById('tg-saved-list').textContent = 'Saved Telegram communities are temporarily unavailable.';
      document.getElementById('tg-excluded-list').textContent = 'Excluded communities are temporarily unavailable.';
    }
  };

  const renderError = (panel, message) => {
    if (!panel) return;
    const list = panel.querySelector('.live-opportunities-list');
    const count = panel.querySelector('.live-opportunities-count');
    count.textContent = 'Unavailable';
    list.innerHTML = `<div class="live-opportunities-error">${escapeHtml(message)}</div>`;
  };

  const loadLive = async (projectId, generation) => {
    const panel = ensurePanel();
    if (!panel) return;
    try {
      const response = await fetch(`/customer/workspace/${encodeURIComponent(projectId)}/live-opportunities`, {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (generation !== loadGeneration || currentProjectId() !== projectId) return;
      if (response.status === 401 || response.status === 403) {
        targetsSnapshot = null;
        panel.classList.add('hidden');
        return;
      }
      if (!response.ok) throw new Error(`Live opportunities unavailable (${response.status})`);
      const payload = await response.json();
      if (generation !== loadGeneration || currentProjectId() !== projectId) return;
      panel.classList.remove('hidden');
      render(Array.isArray(payload) ? payload : []);
    } catch (error) {
      if (generation !== loadGeneration || currentProjectId() !== projectId) return;
      targetsSnapshot = null;
      renderError(panel, error && error.message ? error.message : 'Live opportunities are temporarily unavailable.');
    }
  };

  const loadResearch = async (projectId) => {
    const panel = ensureResearchPanel();
    if (!panel) return;
    try {
      const response = await fetch(`/customer/workspace/${encodeURIComponent(projectId)}/research-communities`, {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (currentProjectId() !== projectId) return;
      if (response.status === 401 || response.status === 403) {
        panel.classList.add('hidden');
        return;
      }
      if (!response.ok) throw new Error(`Research communities unavailable (${response.status})`);
      const payload = await response.json();
      if (currentProjectId() !== projectId) return;
      panel.classList.remove('hidden');
      renderResearch(Array.isArray(payload) ? payload : []);
    } catch (error) {
      if (currentProjectId() !== projectId) return;
      renderError(panel, error && error.message ? error.message : 'Research communities are temporarily unavailable.');
    }
  };

  const searchRequestId = () => {
    if (window.crypto.randomUUID) return window.crypto.randomUUID();
    const bytes = window.crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    return Array.from(bytes, (n, i) => ([4,6,8,10].includes(i) ? '-' : '') + n.toString(16).padStart(2,'0')).join('');
  };

  const clearDiscovery = projectId => {
    document.querySelector('[data-searxng-history]')?.remove();
    discoveryReadState = {projectId, status:'FAILED'};
    manualAttempt = null;
    window.clearTimeout(manualTimer);
    activitySnapshot = null; workspaceSnapshot = null; renderActivityStatus();
  };

  const pollManualSearch = (projectId, delay = 10000) => {
    window.clearTimeout(manualTimer);
    manualTimer = window.setTimeout(() => {
      if (currentProjectId() !== projectId) return;
      if (document.visibilityState === 'hidden') pollManualSearch(projectId);
      else loadDiscovery(projectId, {polling:true});
    }, delay);
  };

  const requestManualSearch = async event => {
    const projectId = currentProjectId();
    const run = activitySnapshot?.discovery?.manual_search;
    const source = event.currentTarget.dataset.requestSource;
    const option = source ? findSource(run?.options, source) : run;
    if (event.currentTarget.disabled || !projectId || activitySnapshot?.projectId !== projectId ||
        discoveryReadState?.status !== 'READY' || option?.can_request !== true || manualBusy(run) ||
        manualAttempt?.posting) return;
    // An unconfirmed request may already be queued. Only a retry of the same action reuses its ID.
    const retry = manualAttempt?.projectId === projectId && manualAttempt.source === source;
    const attempt = {projectId, source, posting:true, id:retry ? manualAttempt.id : null};
    manualAttempt = attempt;
    ++discoveryGeneration;
    window.clearTimeout(manualTimer);
    renderActivityStatus();
    const current = () => manualAttempt === attempt && currentProjectId() === projectId;
    try {
      attempt.id ||= searchRequestId();
      const response = await fetch(`/customer/workspace/${encodeURIComponent(projectId)}/telegram-discovery/requests`, {
        method:'POST', credentials:'same-origin', signal:window.AbortSignal.timeout?.(15000),
        headers:{Accept:'application/json','Content-Type':'application/json','X-Partizan-Manual-Search':'1'},
        body:JSON.stringify({request_id:attempt.id, source}),
      });
      if (!current()) return;
      if ([401,403,404].includes(response.status)) {
        document.getElementById(DISCOVERY_PANEL_ID)?.classList.add('hidden');
        return clearDiscovery(projectId);
      }
      if (!response.ok) throw new Error('Search request not confirmed');
      const result = await response.json();
      if (!current()) return;
      if (!result?.state) throw new Error('Missing search status');
      manualAttempt = null;
      activitySnapshot.discovery.manual_search = result;
      renderActivityStatus();
      if (manualBusy(result) || result.reason === 'SEARCH_IN_PROGRESS') pollManualSearch(projectId);
      else if (result.state === 'COMPLETED') await load();
      else await loadDiscovery(projectId);
    } catch {
      if (!current()) return;
      attempt.posting = false;
      attempt.failed = true;
      await loadDiscovery(projectId);
    }
  };

  const loadDiscovery = async (projectId, {polling = false, targetsLoading = false} = {}) => {
    const panel = ensureDiscoveryPanel();
    if (!panel || (manualAttempt?.projectId === projectId && manualAttempt.posting)) return;
    window.clearTimeout(manualTimer);
    const previous = activitySnapshot?.projectId === projectId ? activitySnapshot.discovery?.manual_search : null;
    const generation = ++discoveryGeneration;
    let hasNoSearchHistory = null;
    if (!polling) {
      discoveryReadState = { projectId, status: 'LOADING' }; renderActivityStatus();
    }
    try {
      const response = await fetch(`/customer/workspace/${encodeURIComponent(projectId)}/telegram-discovery`, {
        credentials: 'same-origin',
        cache: 'no-store', signal:window.AbortSignal.timeout?.(15000),
        headers: { Accept: 'application/json' },
      });
      if (currentProjectId() !== projectId) return;
      if (generation !== discoveryGeneration) return;
      if (response.status === 401 || response.status === 403 || response.status === 404) {
        panel.classList.add('hidden');
        clearDiscovery(projectId);
        return;
      }
      if (!response.ok) throw new Error(`Telegram discovery unavailable (${response.status})`);
      const payload = await response.json();
      if (currentProjectId() !== projectId) return;
      if (generation !== discoveryGeneration) return;
      discoveryReadState = { projectId, status: 'READY' };
      hasNoSearchHistory = payload?.status === 'NOT_RUN' && !payload.latest_search && !payload.last_run_at
        && !payload.additional_community_search && !payload.last_telegram_query && !['SEARCHING','SCHEDULED','RETRY_SCHEDULED'].includes(payload.activity?.state);
      const run = payload?.manual_search;
      if (manualBusy(run) || (run?.request_id && manualAttempt?.id === run.request_id)) manualAttempt = null;
      if (manualBusy(run)) {
        pollManualSearch(projectId);
        if (polling && previous?.state === run.state && previous.request_id === run.request_id &&
            activitySnapshot?.data?.state === payload.activity?.state) return;
      } else if (run) {
        // The server decides whether a new request is allowed, even after a known wait.
        const now = Date.parse(payload.activity?.as_of) || Date.now();
        const options = Array.isArray(run.options) ? run.options : [];
        const times = [run, ...options].filter(option => option?.retry_at && !option.can_request)
          .map(option => Date.parse(option.retry_at) - now).filter(delay => delay > 0);
        if (times.length) pollManualSearch(projectId, Math.min(Math.min(...times) + 500, 2147483647));
      }
      renderDiscovery(payload);
      if (!targetsLoading && (manualBusy(previous) || (polling && !previous)) && !manualBusy(run)) {
        await loadTargets(projectId);
      }
    } catch (error) {
      if (currentProjectId() !== projectId) return;
      if (generation !== discoveryGeneration) return;
      if (polling || manualBusy(previous)) pollManualSearch(projectId);
      discoveryReadState = { projectId, status: 'FAILED' };
      activitySnapshot = null; renderActivityStatus();
      renderError(panel, 'Telegram discovery progress is temporarily unavailable.');
    } finally {
      if (projectId === currentProjectId() && generation === discoveryGeneration) {
        discoveryReadState.hasNoSearchHistory = hasNoSearchHistory;
        window.dispatchEvent(new CustomEvent('partizan:discovery-launch-state', {detail:{projectId, hasNoSearchHistory}}));
      }
    }
  };

  const loadTargets = projectId => {
    const generation = ++loadGeneration;
    return Promise.allSettled([loadLive(projectId, generation), loadResearch(projectId), loadCommunities(projectId, generation)]);
  };

  const load = async () => {
    const projectId = currentProjectId();
    if (!projectId) return;
    if (projectId !== lastProjectId) {
      document.querySelector('[data-searxng-history]')?.remove();
      manualAttempt = null;
      window.clearTimeout(manualTimer);
      communitiesTab = 'saved';
      targetsSnapshot = null;
      activitySnapshot = null; workspaceSnapshot = null; renderActivityStatus();
      [PANEL_ID, RESEARCH_PANEL_ID, DISCOVERY_PANEL_ID, COMMUNITIES_PANEL_ID].forEach(id => document.getElementById(id)?.classList.add('hidden'));
    }
    lastProjectId = projectId;
    await Promise.allSettled([loadTargets(projectId), loadDiscovery(projectId, {targetsLoading:true})]);
  };

  const refreshIfProjectChanged = () => {
    const current = currentProjectId();
    if (current && current !== lastProjectId) load().catch(() => {});
  };

  const boot = () => {
    ensureStyles();
    ensurePanel();
    ensureResearchPanel();
    ensureDiscoveryPanel();
    ensureCommunitiesPanel();
    renderActivityStatus();
    load().catch(() => {});
    const switcher = document.getElementById('project-switcher');
    if (switcher) switcher.addEventListener('change', () => window.setTimeout(() => load().catch(() => {}), 120));
    window.addEventListener('popstate', () => load().catch(() => {}));
    window.setInterval(refreshIfProjectChanged, 1500);
    refreshTimer = window.setInterval(() => {
      if (!document.hidden && currentProjectId()) { renderActivityStatus(); load().catch(() => {}); }
    }, 60000);
  };

  window.addEventListener('partizan:workspace-ready', event => {
    const projectId = currentProjectId();
    if (!projectId) return;
    if (event.detail?.projectId && event.detail.projectId !== projectId) return;
    if (event.detail?.data?.project?.project_id && event.detail.data.project.project_id !== projectId) return;
    if (event.detail?.data) workspaceSnapshot = { projectId, data: event.detail.data };
    renderActivityStatus();
    loadDiscovery(projectId).catch(() => {});
  });

  window.addEventListener('partizan:languagechange', () => {
    renderActivityStatus();
    if (targetsSnapshot?.projectId === currentProjectId()) render(targetsSnapshot.items);
    const panel = document.getElementById(DISCOVERY_PANEL_ID);
    if (panel && activitySnapshot?.projectId === currentProjectId())
      renderSources(panel, activitySnapshot.discovery);
  });
  window.addEventListener('partizan:launch-state-request', event => {
    const id = event.detail?.projectId;
    if (id && id === currentProjectId() && discoveryReadState?.projectId === id) {
      window.dispatchEvent(new CustomEvent('partizan:discovery-launch-state', {
        detail:{projectId:id, hasNoSearchHistory:discoveryReadState.hasNoSearchHistory ?? null},
      }));
    }
  });

  window.addEventListener('beforeunload', () => {
    if (refreshTimer) window.clearInterval(refreshTimer);
    window.clearTimeout(manualTimer);
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, { once: true });
  else boot();
})();
