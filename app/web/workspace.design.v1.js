/* Layout only: reuse live DOM, native handlers and server-provided channel capabilities. */
(() => {
  const $ = (id) => document.getElementById(id);
  const workspace = $('workspace');
  if (!workspace) return;
  const panel = (name) => document.querySelector(`[data-tab-panel="${name}"]`);
  const activity = panel('activity');
  const dialog = $('design-next-dialog');
  const content = $('design-next-content');
  const resultsNav = $('design-results-nav');
  let resultSection = 'performance';
  let navigatingResult = false;
  let growthData = null;
  let workspaceSection = 'results';
  const nav = document.querySelector('.ws-nav');
  nav.querySelector('[data-tab="overview"]').textContent = 'Overview';
  const routeButtons = [];
  ['Activity', 'Strategy'].forEach(label => {
    const button = document.createElement('button'); button.type = 'button';
    button.className = 'ws-section-button'; button.textContent = label;
    button.dataset.workspaceSection = label.toLowerCase();
    button.addEventListener('click', () => showResult(label === 'Activity' ? 'history' : 'research'));
    nav.querySelector('[data-tab="channels"]').before(button); routeButtons.push(button);
  });
  const projectEntry = document.createElement('button'); projectEntry.type = 'button';
  projectEntry.id = 'workspace-project-entry'; projectEntry.className = 'ws-section-button';
  projectEntry.textContent = 'About project'; document.querySelector('.ws-account').prepend(projectEntry);
  projectEntry.addEventListener('click', () => {
    workspaceSection = 'project'; navigatingResult = true;
    settings.dataset.projectNavigation = 'true'; settings.click(); delete settings.dataset.projectNavigation;
    navigatingResult = false;
    syncTabs();
  });
  const pauseNotice = document.createElement('div'); pauseNotice.className = 'workspace-global-pause';
  pauseNotice.hidden = true;
  const pauseText = document.createElement('span'); pauseText.textContent = 'Acquisition is paused. Previous results remain available.';
  const resume = document.createElement('button'); resume.type = 'button'; resume.className = 'button button-primary';
  resume.textContent = 'Resume Partizan'; resume.addEventListener('click', () => $('resume-button').click());
  pauseNotice.append(pauseText, resume); workspace.prepend(pauseNotice);
  const money = (value) => typeof value === 'number' && Number.isFinite(value)
    ? `$${value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: value > 0 && value < 0.01 ? 3 : 2 })}` : '—';
  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
  const setText = (node, value) => {
    if (node && node.textContent !== value) node.textContent = value;
  };
  const closeReview = () => { if (dialog.open) dialog.close(); };
  const revealControl = (node) => {
    for (let parent = node?.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
  };
  window.addEventListener('partizan:reveal-control', (event) => {
    const node = $(event.detail.id) || document.querySelector(event.detail.selector || ':not(*)');
    revealControl(node);
    if (node && activity.contains(node)) {
      resultSection = node.closest('[data-design-group]')?.dataset.designGroup || 'progress';
      filterResults();
    }
  });

  // Move the existing, already bound buttons; never create a second tab controller.
  const settings = document.querySelector('.tab-button[data-tab="settings"]');
  settings.classList.add('ws-icon-button');
  document.querySelector('.ws-account').append(settings);
  const tests = $('autoresearch-tab');
  if (tests) {
    tests.dataset.designResult = 'tests';
    resultsNav.querySelector('[data-design-result="tests"]').replaceWith(tests);
  }
  const fold = (node, label, id) => {
    if (!node || node.closest('.design-disclosure')) return;
    const details = document.createElement('details'); details.className = 'design-disclosure';
    if (id) details.id = id;
    const summary = document.createElement('summary'); summary.textContent = label;
    node.before(details); details.append(summary, node);
  };
  fold(document.querySelector('.balance-card'), 'Budget', 'design-budget');
  fold(document.querySelector('.guardrail-card'), 'Spending limits');
  fold(document.querySelector('.integrations-card'), 'Connected accounts', 'design-accounts');
  $('growth-run-controls').append(...document.querySelectorAll('.hero-actions .ws-run-state'));

  const organize = () => {
    // Keep native funding handlers and metric sources available for Home mirrors,
    // without repeating the old financial dashboard inside Results / Activity.
    ['performance-metrics', 'performance-finance'].forEach(id => { if ($(id)) $(id).hidden = true; });
    ['activation-card', 'channel-choice-card', 'execution-request-card'].forEach((id) => {
      const node = $(id); if (node && node.parentElement !== content) content.append(node);
    });
    fold($('autoresearch-overview'), 'Continuous learning · details', 'growth-learning-details');
    ['autoresearch-overview', 'performance-finance', 'performance-metrics', 'performance-overview'].forEach((id) => {
      const node = $(id);
      const wrapper = node?.closest('.design-disclosure') || node;
      if (wrapper && wrapper.parentElement !== activity) {
        wrapper.dataset.designGroup = 'progress'; activity.prepend(wrapper);
      }
    });
    const snapshotCard = document.querySelector('.channel-snapshot-card');
    if (snapshotCard && snapshotCard.parentElement !== panel('channels')) {
      panel('channels').prepend(snapshotCard);
      snapshotCard.querySelector('.section-head')?.remove();
    }
    fold(document.querySelector('.channels-card'), 'Channel details & connections', 'design-channel-details');
    Array.from(activity.children).forEach((node) => {
      if (!node.dataset.designGroup) node.dataset.designGroup = node.id === 'community-action-inbox' ? 'history' : 'progress';
    });
    const searchStatus = $('telegram-discovery-panel');
    if (searchStatus && activity.firstElementChild !== searchStatus) activity.prepend(searchStatus);
    filterResults();
  };
  const filterResults = () => {
    Array.from(activity.children).forEach((node) => {
      node.toggleAttribute('data-design-hidden', node.dataset.designGroup !== resultSection);
    });
    resultsNav.querySelectorAll('button').forEach((button) => {
      button.hidden = workspaceSection === 'activity'
        ? !['history', 'progress'].includes(button.dataset.designResult)
        : workspaceSection === 'strategy' ? !['research', 'tests'].includes(button.dataset.designResult) : true;
      const active = button.dataset.designResult === resultSection;
      if (active) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
  };
  const activeTab = () => document.querySelector('[data-tab-panel]:not(.hidden)')?.dataset.tabPanel || 'overview';
  const syncTabs = () => {
    const tab = activeTab();
    const signedIn = !workspace.classList.contains('hidden');
    const productCard = $('project-details-card');
    if (!signedIn && productCard?.dataset.projectId) {
      productCard.dataset.projectId = '';
      delete productCard.dataset.rescanLoadedFor;
      productCard.renderProjectEvidence?.(null);
      productCard.renderProductSummary?.(null);
    }
    const onResults = tab === 'activity' || tab === 'experiments';
    document.querySelector('.ws-nav').classList.toggle('hidden', !signedIn);
    settings.classList.toggle('hidden', !signedIn);
    resultsNav.classList.toggle('hidden', !onResults || workspaceSection === 'results');
    projectEntry.hidden = !signedIn;
    const projectName = growthData?.project?.name || $('project-details-name')?.textContent || 'Project';
    setText(projectEntry, growthData?.performance?.periods?.['7']?.acquisition ? 'Product brief & sources' : `About ${projectName}`);
    routeButtons.forEach(button => {
      const selected = onResults && button.dataset.workspaceSection === workspaceSection;
      if (selected) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
    });
    const projectMode = tab === 'settings' && workspaceSection === 'project';
    panel('settings').classList.toggle('workspace-project-mode', projectMode);
    Array.from(panel('settings').children).forEach(node => {
      node.toggleAttribute('data-project-hidden', projectMode && !node.matches('.project-details-card') && !node.querySelector('.project-details-card'));
    });
    document.querySelectorAll('.tab-button').forEach((button) => {
      const selected = (button.dataset.tab === tab || (button.dataset.tab === 'activity' && onResults))
        && !(button.dataset.tab === 'activity' && workspaceSection !== 'results');
      button.classList.toggle('active', selected);
      if (selected) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
    setText($('design-page-title'), projectMode ? projectName : onResults
      ? ({ results: 'Results', activity: 'Activity', strategy: 'Strategy' })[workspaceSection]
      : ({ overview: growthData?.performance?.periods?.['7']?.acquisition ? 'Your promotion' : 'Your growth', channels: 'Channels', settings: 'Settings' })[tab] || 'Your growth');
    $('workspace-status').hidden = true;
    document.querySelector('.hero-actions').hidden = tab !== 'overview';
    $('design-page-subtitle').hidden = false;
    setText($('design-page-subtitle'), projectMode ? 'Your product, sources and saved versions.' : onResults ? ({results:'Recorded outcomes, work and spending.',activity:'Completed work, saved drafts and current activity.',strategy:'Who we are looking for, how we write, and the evidence behind the approach.'})[workspaceSection] : ({ overview: 'Your results, while Partizan does the work.', channels: 'Choose where to find your customers.', settings: 'Your budget, accounts and project.' })[tab] || '');
    if (tab === 'experiments') resultSection = 'tests';
    else if (tab === 'activity' && resultSection === 'tests') resultSection = 'performance';
    filterResults();
    if (tab !== 'overview' || !signedIn) closeReview();
  };
  const showResult = (name) => {
    workspaceSection = ['progress', 'history'].includes(name) ? 'activity' : ['research', 'tests'].includes(name) ? 'strategy' : 'results';
    resultSection = name;
    const button = name === 'tests' ? tests : document.querySelector('.tab-button[data-tab="activity"]');
    navigatingResult = true;
    if (button) button.dataset.workspaceInternalNavigation = 'true';
    button?.click();
    if (button) delete button.dataset.workspaceInternalNavigation;
    navigatingResult = false;
    filterResults(); syncTabs();
  };
  document.querySelectorAll('[data-design-result]').forEach((button) => {
    if (button === tests) return;
    button.addEventListener('click', () => showResult(button.dataset.designResult));
  });
  document.querySelector('.ws-nav [data-tab="activity"]').addEventListener('click', () => {
    // Explicitly choosing Results from the header returns to its Performance screen.
    if (!navigatingResult) { resultSection = 'performance'; workspaceSection = 'results'; }
    syncTabs();
  });
  settings.addEventListener('click', () => { if (!navigatingResult) workspaceSection = 'settings'; syncTabs(); });
  $('design-review').addEventListener('click', () => {
    if ($('design-review').dataset.reviewCommunityAction) return;
    if ($('design-review').dataset.resultTarget) {
      showResult($('design-review').dataset.resultTarget); return;
    }
    if (!dialog.open) dialog.showModal();
  });
  $('design-close-review').addEventListener('click', closeReview);
  $('design-add-funds').addEventListener('click', () => {
    $('design-budget').open = true;
    $('overview-fund-button').click();
  });
  $('growth-balance-details').addEventListener('click', () => {
    if (growthData?.performance?.periods?.['7']?.acquisition) return;
    document.querySelector('.tab-button[data-tab="settings"]').click();
    $('design-budget').open = true;
    $('design-budget').querySelector('summary').focus();
  });
  document.addEventListener('click', (event) => {
    if (!event.target.closest('#project-menu')) $('project-menu').open = false;
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && $('project-menu').open) {
      $('project-menu').open = false; $('project-menu').querySelector('summary').focus();
    }
  });

  const syncSummary = () => {
    document.querySelectorAll('[data-mirror]').forEach((target) => {
      const source = $(target.dataset.mirror);
      if (!source) return;
      const value = source.textContent.trim();
      setText(target, target.hasAttribute('data-currency') && !value.startsWith('$') && value !== '—' ? `$${value}` : value);
    });
    const choice = [$('execution-request-card'), $('channel-choice-card'), $('activation-card')]
      .find((node) => node && !node.classList.contains('hidden'));
    const draft = document.querySelector('#community-action-inbox .community-action-card[data-action-status="PREPARED"], #community-action-inbox .community-action-card[data-action-status="APPROVED"]');
    const draftReview = draft?.querySelector('[data-review-community-action]');
    const current = $('current-work')?.querySelector('div');
    const paused = workspace.dataset.autopilotStatus === 'PAUSED';
    pauseNotice.hidden = !paused || workspace.classList.contains('hidden');
    const title = draftReview ? draft.querySelector('strong').textContent : choice?.querySelector('h2')?.textContent || (paused ? 'Partizan is paused' : current?.querySelector('strong')?.textContent || 'Your next move will appear here.');
    const copy = draftReview ? draft.querySelector('.community-action-copy').textContent : choice?.querySelector(':scope > .section-copy')?.textContent || (paused ? 'Your comments and results are saved. Resume Partizan when you want automatic activity to continue.' : current?.querySelector('span')?.textContent || 'Partizan is checking your project for a useful next step.');
    setText($('design-next-title'), title); setText($('design-next-copy'), copy);
    const historyLink = !draftReview && !choice;
    $('design-review').disabled = false;
    if (historyLink) $('design-review').dataset.resultTarget = 'history';
    else delete $('design-review').dataset.resultTarget;
    if (draftReview) $('design-review').dataset.reviewCommunityAction = draftReview.dataset.reviewCommunityAction;
    else delete $('design-review').dataset.reviewCommunityAction;
    setText($('design-review'), draftReview ? 'Review comment →' : historyLink ? 'View activity →' : choice?.id === 'execution-request-card' ? 'Review exact action →' : 'Review next move →');
    setText($('design-next-label'), draftReview ? 'Ready for your review' : paused ? 'You are in control' : 'Your next move');
    const published = [...document.querySelectorAll('#community-action-inbox .community-action-card[data-action-status="EXECUTED"]')]
      .sort((a, b) => (b.dataset.executedAt || '').localeCompare(a.dataset.executedAt || ''))[0];
    setText($('design-recent-title'), published ? (published.dataset.actionType === 'COMMENT' ? 'Comment published' : 'Message published') : 'No confirmed publications yet');
    setText($('design-recent-copy'), published ? published.querySelector('strong').textContent : 'Published messages will appear in Activity.');
    document.querySelector('.ws-recent-check').hidden = !published;
    $('home-review-tools').hidden = !draftReview && !choice;
    const draftCount = document.querySelectorAll('#community-action-inbox .community-action-card:is([data-action-status="PREPARED"],[data-action-status="APPROVED"])').length;
    setText($('home-review-count'), draftCount ? `· ${draftCount} saved ${draftCount === 1 ? 'draft' : 'drafts'}` : '');
    syncGrowth(draftCount);
    const select = $('project-switcher');
    setText($('design-project-name'), select.options[select.selectedIndex]?.textContent || 'Your projects');
  };
  const syncGrowth = (draftCount = 0) => {
    if (!growthData) return;
    if (window.PartizanWorkspaceV3?.renderHome(growthData)) return;
    const overview = growthData.autopilot || {};
    const results = growthData.growth_results;
    const balance = overview.growth_balance || {};
    const observed = results?.measurement_state === 'OBSERVED' && Number.isInteger(results.paid_customers);
    const total = observed ? results.paid_customers : null;
    setText($('growth-customers'), total == null ? '—' : String(total));
    setText($('growth-customers-note'), observed ? 'Unique recorded customers' : 'No payment data yet');
    setText($('growth-spend'), money(balance.used_usd));
    setText($('growth-cac'), total > 0 && typeof balance.used_usd === 'number' ? money(balance.used_usd / total) : '—');
    setText($('growth-cac-note'), total > 0 ? 'Total spent ÷ customers' : 'No payment data yet');
    setText($('growth-balance-note'), balance.reserved_usd > 0
      ? `${money(balance.reserved_usd)} reserved. Available balance excludes these funds.` : 'Unused funds remain in your balance.');
    const paused = overview.autopilot_status === 'PAUSED';
    const days = observed && Array.isArray(results.daily_customers) ? results.daily_customers : [];
    const chartSignature = JSON.stringify(days);
    if ($('growth-daily').dataset.signature !== chartSignature) {
      $('growth-daily').dataset.signature = chartSignature;
      if (!days.length) $('growth-daily').innerHTML = '<p class="growth-no-data">No payment data yet. Publication activity is shown separately.</p>';
      else {
        const peak = Math.max(1, ...days.map(day => Number(day.customers) || 0));
        $('growth-daily').innerHTML = `<div class="growth-bars" role="img" aria-label="${escapeHtml('Recorded new paying customers by day, UTC. ' + days.map(day => `${day.day}: ${day.customers}`).join('; '))}">${days.map(day => {
          const count = Math.max(0, Number(day.customers) || 0);
          const date = new Date(`${day.day}T00:00:00Z`);
          const label = Number.isNaN(date.getTime()) ? String(day.day) : date.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
          return `<div class="growth-bar-column"><div class="growth-bar-space"><span>${count}</span><div class="growth-bar" style="height:${Math.round(90 * count / peak)}px"></div></div><small>${escapeHtml(label)}</small></div>`;
        }).join('')}</div>`;
      }
    }
    setText($('growth-tracking-note'), observed ? 'Recorded payment events · First payment per identified customer · UTC'
      : 'Customer results need attributed payment events from your product. Missing measurement is not zero customers.');
    const names = { TELEGRAM: 'Telegram', REDDIT: 'Reddit', INSTAGRAM: 'Instagram & Facebook', TIKTOK: 'TikTok' };
    const channelHtml = (growthData.channels || []).filter(channel => channel.mode !== 'OFF'
      || (results?.customers_by_platform?.[channel.platform] || 0) > 0).map(channel => {
      const count = observed ? (results.customers_by_platform?.[channel.platform] || 0) : null;
      const state = channel.mode === 'OFF' ? 'Off · Results stay visible' : paused ? 'Paused'
        : channel.mode === 'RESEARCH_ONLY' ? 'Research only' : channel.execution_ready === true
          ? 'Enabled · Ready for eligible activity' : 'Enabled · Setup or permissions need attention';
      return `<div class="growth-channel"><div><strong>${escapeHtml(names[channel.platform] || channel.label || channel.platform)}</strong><small>${escapeHtml(state)}</small></div><span>${count == null ? 'No payment data' : `${count} recorded ${count === 1 ? 'customer' : 'customers'}`}</span></div>`;
    }).join('') || '<p class="growth-no-data">No channels enabled. Manage your channels to continue.</p>';
    if ($('growth-channels').innerHTML !== channelHtml) $('growth-channels').innerHTML = channelHtml;
    const publications = [...document.querySelectorAll('#community-action-inbox .community-action-card[data-action-status="EXECUTED"]')].sort((a, b) => (b.dataset.executedAt || '').localeCompare(a.dataset.executedAt || '')).slice(0, 3);
    $('growth-publication-details').hidden = !publications.length;
    const publicationHtml = publications.map(card => `<article><strong>${escapeHtml(card.querySelector('strong').textContent)}</strong><p>${escapeHtml(card.querySelector('.community-action-copy').textContent)}</p><small>${escapeHtml(card.querySelector('summary span')?.textContent || 'Date not recorded')}</small></article>`).join('');
    if ($('growth-publication-list').innerHTML !== publicationHtml) $('growth-publication-list').innerHTML = publicationHtml;
  };
  const syncChannels = () => {
    $('channel-snapshot').querySelectorAll('[data-platform]').forEach((row) => {
      if (!row.classList.contains('channel-snapshot-row') || row.querySelector('[data-design-manage]')) return;
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'ws-text-link design-manage-channel';
      button.dataset.designManage = row.dataset.platform; button.textContent = 'Manage ›';
      button.setAttribute('aria-label', `Manage ${row.querySelector('strong')?.textContent || row.dataset.platform}`);
      button.addEventListener('click', () => {
        if (row.dataset.platform === 'TELEGRAM') {
          window.dispatchEvent(new CustomEvent('partizan:manage-channel', { detail: { platform: 'TELEGRAM' } }));
          return;
        }
        $('design-channel-details').open = true;
        const target = Array.from($('channels-table-body').querySelectorAll('[data-execution-platform]'))
          .find((node) => node.dataset.executionPlatform === row.dataset.platform);
        target?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        target?.querySelector('select, input, button')?.focus({ preventScroll: true });
      });
      row.querySelector('.channel-snapshot-name')?.after(button);
    });
  };
  document.addEventListener('click', (event) => {
    if (event.target.closest('[data-focus-channel]')) $('design-channel-details').open = true;
  }, true);
  const structureObserver = new MutationObserver(organize);
  structureObserver.observe(panel('overview'), { childList: true });
  structureObserver.observe(activity, { childList: true });
  structureObserver.observe(panel('settings'), { childList: true });
  const tabObserver = new MutationObserver(syncTabs);
  [workspace, ...document.querySelectorAll('[data-tab-panel]')].forEach((node) => {
    tabObserver.observe(node, { attributes: true, attributeFilter: ['class'] });
  });
  const summaryObserver = new MutationObserver(syncSummary);
  [content, $('current-work'), $('decisions'), $('project-switcher'), ...document.querySelectorAll('[id^="metric-"]')].forEach((node) => {
    if (node) summaryObserver.observe(node, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class'] });
  });
  new MutationObserver(syncChannels).observe($('channel-snapshot'), { childList: true });
  const receiveWorkspace = (event) => {
    if (event.detail?.data) growthData = event.detail.data;
    organize(); syncSummary(); syncTabs(); syncChannels();
  };
  window.addEventListener('partizan:workspace-ready', receiveWorkspace);
  window.addEventListener('partizan:workspace-snapshot', receiveWorkspace);
  window.addEventListener('partizan:workspace-loading', () => { growthData = null; });
  window.addEventListener('partizan:workspace-navigate', event => {
    const section = event.detail?.section;
    if (section === 'results') showResult('performance');
    else if (section === 'activity') showResult(event.detail.view === 'progress' ? 'progress' : 'history');
    else if (section === 'strategy') showResult(event.detail.view === 'tests' ? 'tests' : 'research');
    else if (section === 'project') projectEntry.click();
    else if (['overview', 'channels', 'settings'].includes(section)) {
      document.querySelector(`.tab-button[data-tab="${section}"]`)?.click();
    }
  });
  window.addEventListener('partizan:community-actions-rendered', syncSummary);
  summaryObserver.observe(workspace, { attributes: true, attributeFilter: ['data-autopilot-status'] });
  organize(); syncSummary(); syncTabs(); syncChannels();
})();
