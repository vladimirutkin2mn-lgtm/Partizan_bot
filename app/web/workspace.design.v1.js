/* Layout only: reuse live DOM, native handlers and server-provided channel capabilities. */
(() => {
  const $ = (id) => document.getElementById(id);
  const workspace = $('workspace');
  if (!workspace) return;
  const panel = (name) => document.querySelector(`[data-tab-panel="${name}"]`);
  const activity = panel('activity');
  // Activity's independent columns must not share row heights with one another.
  const activityMain = document.createElement('div');
  activityMain.className = 'v5-activity-main'; activityMain.dataset.designGroup = 'progress';
  const activitySide = document.createElement('div');
  activitySide.className = 'v5-activity-side'; activitySide.dataset.designGroup = 'progress';
  // The search status comes first in the single-column reading order.
  activity.append(activitySide, activityMain);
  const dialog = $('design-next-dialog');
  const content = $('design-next-content');
  const resultsNav = $('design-results-nav');
  let resultSection = 'performance';
  let navigatingResult = false;
  let growthData = null;
  let workspaceSection = 'results';
  let preserveSectionScroll = false;
  const scrollToSectionStart = () => {
    if (!preserveSectionScroll) window.scrollTo({ top: 0, left: 0, behavior: 'instant' });
  };
  const nav = document.querySelector('.ws-nav');
  nav.querySelector('[data-tab="overview"]').textContent = 'Overview';
  const routeButtons = [];
  const more = document.createElement('button');
  more.type = 'button'; more.className = 'ws-section-button task-more'; more.textContent = 'More';
  const morePanel = document.createElement('div');
  morePanel.id = 'workspace-more-panel'; morePanel.className = 'task-more-panel';
  morePanel.setAttribute('role', 'group'); morePanel.setAttribute('aria-label', 'More workspace sections');
  more.setAttribute('aria-expanded', 'false'); more.setAttribute('aria-controls', morePanel.id);
  nav.id = 'workspace-navigation';
  const toggleMore = open => {
    nav.classList.toggle('task-menu-open', open);
    more.setAttribute('aria-expanded', String(open));
  };
  more.addEventListener('click', () => toggleMore(!nav.classList.contains('task-menu-open')));
  nav.addEventListener('keydown', e => {
    if (e.key === 'Escape' && nav.classList.contains('task-menu-open')) { toggleMore(false); more.focus(); }
  });
  const queue = $('workspace-review-queue'), homeReview = $('workspace-next-review');
  const archivedDrafts = document.createElement('details');
  archivedDrafts.id = 'review-previous-drafts';
  archivedDrafts.className = 'design-disclosure';
  archivedDrafts.dataset.designGroup = 'review';
  archivedDrafts.hidden = true;
  queue.after(archivedDrafts);
  let actionRead = {state:'loading', items:[]}, actionProject = null;
  let reviewQueueMarkup = '', reviewArchiveMarkup = '';
  const mobileBalance = document.createElement('button');
  mobileBalance.type = 'button'; mobileBalance.className = 'ws-section-button task-mobile-balance';
  mobileBalance.dataset.v3Balance = ''; mobileBalance.textContent = 'Growth balance';
  mobileBalance.addEventListener('click', () => {
    if (!$('workspace-balance-entry') || !growthData?.performance?.periods?.['7']?.acquisition) {
      settings.click(); $('design-budget').open = true;
    }
  });
  ['Review queue', 'Activity', 'Strategy'].forEach(label => {
    const button = document.createElement('button'); button.type = 'button';
    button.className = 'ws-section-button'; button.textContent = label;
    button.dataset.workspaceSection = label === 'Review queue' ? 'review' : label.toLowerCase();
    if (label === 'Review queue') {
      const badge = document.createElement('span'); badge.id = 'task-review-badge'; badge.hidden = true;
      button.append(badge);
    }
    button.addEventListener('click', () => showResult(({ 'Review queue':'review', Activity:'progress', Strategy:'research' })[label], false));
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
  const manage = document.createElement('span'); manage.className = 'task-nav-label'; manage.textContent = 'Manage';
  const pauseNotice = document.createElement('div'); pauseNotice.className = 'workspace-global-pause';
  pauseNotice.hidden = true;
  const pauseText = document.createElement('span'); pauseText.textContent = 'Acquisition is paused. Previous results remain available.';
  const pausedLabel = document.createElement('strong');
  pausedLabel.dataset.i18n = 'На паузе'; pausedLabel.textContent = 'Paused';
  pauseText.className = 'sr-only';
  pauseNotice.append(pausedLabel, pauseText, $('resume-button'));
  document.querySelector('.ws-page-heading .hero-actions').append(pauseNotice);
  const money = (value) => typeof value === 'number' && Number.isFinite(value)
    ? `$${value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: value > 0 && value < 0.01 ? 3 : 2 })}` : '—';
  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
  const setText = (node, value) => {
    if (node && (window.PartizanLocale?.originalText(node) ?? node.textContent) !== value) node.textContent = value;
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
  settings.removeAttribute('aria-label'); settings.textContent = 'Project settings';
  projectEntry.textContent = 'Product brief';
  const primary = document.createElement('span'); primary.className = 'task-nav-label task-nav-primary'; primary.textContent = 'Workspace';
  const homeTab = nav.querySelector('[data-tab="overview"]'), resultsTab = nav.querySelector('[data-tab="activity"]');
  homeTab.addEventListener('click', () => window.PartizanChannels?.refreshDrafts());
  const channelsTab = nav.querySelector('[data-tab="channels"]');
  const mobileNav = window.matchMedia?.('(max-width:760px)');
  const arrangeNavigation = () => {
    toggleMore(false);
    if (mobileNav?.matches) {
      nav.append(primary, homeTab, routeButtons[0], resultsTab, more, morePanel);
      morePanel.append(routeButtons[1], manage, channelsTab, routeButtons[2], projectEntry, settings, mobileBalance);
    } else {
      nav.append(primary, homeTab, routeButtons[0], routeButtons[1], resultsTab, manage,
        channelsTab, routeButtons[2], projectEntry, settings, mobileBalance, more, morePanel);
    }
  };
  mobileNav?.addEventListener('change', arrangeNavigation);
  arrangeNavigation();
  const navIcons = [
    [homeTab, 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z'],
    [routeButtons[0], 'm3 13 3-8h12l3 8v6H3z M3 13h5l2 3h4l2-3h5'],
    [routeButtons[1], 'M3 12h5l3-7 4 14 3-7h4'],
    [resultsTab, 'M3 20h18 M6 16v-5m6 5V4m6 12V8'],
    [routeButtons[2], 'm12 3 9 5-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5'],
    [channelsTab, 'M5 5h4v4H5z M15 5h4v4h-4z M10 15h4v4h-4z M7 9v3h10V9 M12 12v3'],
    [projectEntry, 'M6 3h9l3 3v15H6z M9 10h6m-6 4h6m-6 4h4'],
    [settings, 'M4 7h16 M4 17h16 M9 4v6 M15 14v6'],
    [mobileBalance, 'M4 5h16v14H4z M13 10h7v5h-7z'],
    [more, 'M5 12h.01 M12 12h.01 M19 12h.01'],
  ];
  navIcons.forEach(([button, path]) => {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox','0 0 24 24'); svg.setAttribute('aria-hidden','true');
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'path'); line.setAttribute('d',path);
    svg.append(line); button.prepend(svg);
  });
  document.querySelector('.ws-account').prepend($('project-menu'));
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
  fold(document.querySelector('.balance-card'), 'Funding controls', 'design-budget');
  $('design-budget').querySelector('summary').dataset.i18n = 'Пополнение баланса';
  fold(document.querySelector('.guardrail-card'), 'Paid-test permission', 'design-paid-permission');
  $('design-paid-permission').querySelector('summary').dataset.i18n = 'Разрешение на рекламные тесты';
  fold(document.querySelector('.integrations-card'), 'Connected accounts', 'design-accounts');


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
      if (wrapper && wrapper.parentElement !== activity && wrapper.parentElement !== activityMain) {
        wrapper.dataset.designGroup = 'progress'; activity.prepend(wrapper);
      }
    });
    const snapshotCard = document.querySelector('.channel-snapshot-card');
    if (snapshotCard && snapshotCard.parentElement !== panel('channels')) {
      panel('channels').prepend(snapshotCard);
      snapshotCard.querySelector('.section-head')?.remove();
    }
    fold(document.querySelector('.channels-card'), 'Channel details & connections', 'design-channel-details');
    const archives = [
      ['live-opportunities-panel','Saved targets','Сохранённые площадки'],
      ['research-communities-panel','Communities to watch','Сообщества для исследования'],
      ['distribution-results-card','Spending and execution log','Расходы и журнал действий'],
      ['distribution-learning-card','Decisions based on results','Решения по результатам'],
    ];
    for (const [id,label,ru] of archives) {
      const node = $(id);
      if (node?.parentElement !== activity) continue;
      node.removeAttribute('data-design-hidden');
      delete node.dataset.designGroup;
      fold(node, label);
      const wrapper = node.closest('.design-disclosure');
      wrapper.classList.add('v5-activity-archive');
      wrapper.querySelector('summary').dataset.i18n = ru;
    }
    Array.from(activity.children).forEach((node) => {
      if (!node.dataset.designGroup) node.dataset.designGroup = node.id === 'community-action-inbox' ? 'history' : 'progress';
    });
    // Keep the native controls, disclosure state and IDs. Only the top-level
    // progress groups move; Results, review, history and research stay separate.
    for (const node of Array.from(activity.children)) {
      if (node.dataset.designGroup !== 'progress' || node === activityMain || node === activitySide || node.matches('.project-line')) continue;
      node.removeAttribute('data-design-hidden');
      (node.id === 'telegram-discovery-panel' ? activitySide : activityMain).append(node);
    }
    const timeline = $('activity-timeline');
    if (timeline?.parentElement === activityMain && activityMain.firstElementChild !== timeline) activityMain.prepend(timeline);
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
    resultsNav.classList.toggle('hidden', !onResults || ['results', 'review'].includes(workspaceSection));
    projectEntry.hidden = !signedIn;
    const projectName = growthData?.project?.name || $('project-details-name')?.textContent || 'Project';
    nav.dataset.section = workspaceSection;
    workspace.dataset.page = onResults ? workspaceSection : tab === 'settings' && workspaceSection === 'project' ? 'project' : tab;
    const currentMore = onResults
      ? ({ activity: 'Activity', strategy: 'Strategy' })[workspaceSection]
      : tab === 'channels' ? 'Channels' : tab === 'settings' ? (workspaceSection === 'project' ? 'Product brief' : 'Project settings') : null;
    more.classList.toggle('task-more-current', Boolean(currentMore));
    if (currentMore) more.setAttribute('aria-label', `More · Current section: ${currentMore}`);
    else more.removeAttribute('aria-label');
    if (tab === 'settings' && workspaceSection === 'project') projectEntry.setAttribute('aria-current', 'page');
    else projectEntry.removeAttribute('aria-current');
    routeButtons.forEach(button => {
      const selected = onResults && button.dataset.workspaceSection === workspaceSection;
      if (selected) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
    });
    const projectMode = tab === 'settings' && workspaceSection === 'project';
    panel('settings').classList.toggle('workspace-project-mode', projectMode);
    Array.from(panel('settings').children).forEach(node => {
      node.toggleAttribute('data-project-hidden', projectMode && !node.matches('.project-details-card, #project-route') && !node.querySelector('.project-details-card'));
    });
    document.querySelectorAll('.tab-button').forEach((button) => {
      const selected = (button.dataset.tab === tab || (button.dataset.tab === 'activity' && onResults))
        && !(button.dataset.tab === 'activity' && workspaceSection !== 'results');
      button.classList.toggle('active', selected);
      if (selected) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
    setText($('design-page-title'), projectMode ? projectName : onResults
      ? ({ results: 'Results', activity: 'Activity', strategy: 'Strategy', review: 'Review queue' })[workspaceSection]
      : ({ overview: growthData?.performance?.periods?.['7']?.acquisition ? 'Overview' : 'Overview', channels: 'Channels', settings: 'Project settings' })[tab] || 'Your growth');
    $('workspace-status').hidden = true;
    document.querySelector('.hero-actions').hidden = !signedIn;
    $('design-page-subtitle').hidden = false;
    setText($('design-page-subtitle'), projectMode ? 'Your product, sources and saved versions.' : onResults ? ({results:'Recorded outcomes, work and spending.',activity:'Searches, decisions and confirmed deliveries.',review:reviewText('Only drafts marked Ready can be confirmed.', 'Согласовать можно только готовые черновики.'),strategy:'Who we are looking for, how we write, and the evidence behind the approach.'})[workspaceSection] : ({ overview: '', channels: 'Choose what Partizan can do on each platform.', settings: 'Your budget, accounts and project.' })[tab] || '');
    if (tab === 'experiments') resultSection = 'tests';
    else if (tab === 'activity' && resultSection === 'tests') resultSection = 'performance';
    filterResults();
    if (tab !== 'overview' || !signedIn) closeReview();
  };
  const showResult = (name, scroll = true) => {
    if (['review','progress','history'].includes(name)) window.PartizanChannels?.refreshDrafts();
    workspaceSection = name === 'review' ? 'review' : ['progress', 'history'].includes(name) ? 'activity' : ['research', 'tests'].includes(name) ? 'strategy' : 'results';
    resultSection = name;
    const button = name === 'tests' ? tests : document.querySelector('.tab-button[data-tab="activity"]');
    navigatingResult = true;
    if (button) button.dataset.workspaceInternalNavigation = 'true';
    button?.click();
    if (button) delete button.dataset.workspaceInternalNavigation;
    navigatingResult = false;
    filterResults(); syncTabs();
    if (scroll) scrollToSectionStart();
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
      const value = (window.PartizanLocale?.originalText(source) ?? source.textContent).trim();
      setText(target, target.hasAttribute('data-currency') && !value.startsWith('$') && value !== '—' ? `$${value}` : value);
    });
    const choice = [$('execution-request-card'), $('channel-choice-card'), $('activation-card')]
      .find((node) => node && !node.classList.contains('hidden'));
    const activeProject = new URLSearchParams(location.search).get('project');
    const draftReview = actionProject === activeProject ? actionRead.items.find(canReviewNow) : null;
    const current = $('current-work')?.querySelector('div');
    const paused = workspace.dataset.autopilotStatus === 'PAUSED';
    pauseNotice.hidden = !paused || workspace.classList.contains('hidden');
    const title = draftReview ? queueTitle(draftReview) : choice?.querySelector('h2')?.textContent || (paused ? 'Partizan is paused' : current?.querySelector('strong')?.textContent || 'Your next move will appear here.');
    const copy = draftReview ? draftReview.content_text || 'No saved text' : choice?.querySelector(':scope > .section-copy')?.textContent || (paused ? 'Your comments and results are saved. Resume Partizan when you want automatic activity to continue.' : current?.querySelector('span')?.textContent || 'Partizan is checking your project for a useful next step.');
    setText($('design-next-title'), title); setText($('design-next-copy'), copy);
    const historyLink = !draftReview && !choice;
    $('design-review').disabled = false;
    if (historyLink) $('design-review').dataset.resultTarget = 'history';
    else delete $('design-review').dataset.resultTarget;
    if (draftReview) $('design-review').dataset.reviewCommunityAction = draftReview.action_id;
    else delete $('design-review').dataset.reviewCommunityAction;
    setText($('design-review'), draftReview ? 'Review comment →' : historyLink ? 'View activity →' : choice?.id === 'execution-request-card' ? 'Review exact action →' : 'Review next move →');
    setText($('design-next-label'), draftReview ? 'Ready for your review' : paused ? 'You are in control' : 'Your next move');
    const published = [...document.querySelectorAll('#community-action-inbox .community-action-card[data-action-status="EXECUTED"]')]
      .sort((a, b) => (b.dataset.executedAt || '').localeCompare(a.dataset.executedAt || ''))[0];
    setText($('design-recent-title'), published ? (published.dataset.actionType === 'COMMENT' ? 'Comment published' : 'Message published') : 'No confirmed publications yet');
    const recentCopy = $('design-recent-copy');
    recentCopy.toggleAttribute('data-i18n-ignore', Boolean(published));
    if (published) {
      const title = published.querySelector('strong').textContent;
      if (recentCopy.textContent !== title) recentCopy.textContent = title;
    } else {
      setText(recentCopy, 'Published messages will appear in Activity.');
    }
    document.querySelector('.ws-recent-check').hidden = !published;
    $('home-review-tools').hidden = !choice || actionRead.items.some(action => !isPreview(action));
    syncGrowth();
    const select = $('project-switcher');
    const projectName = growthData?.project?.project_id === select.value && growthData.project.name;
    setText($('design-project-name'), projectName || select.options[select.selectedIndex]?.textContent || 'Your projects');
  };
  const syncGrowth = () => {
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
    const balanceEntry = $('workspace-balance-entry');
    if (balanceEntry) {
      balanceEntry.hidden = typeof balance.available_usd !== 'number';
      setText(balanceEntry, `${money(balance.available_usd)} available ↗`);
      balanceEntry.setAttribute('aria-label', `Growth balance · ${money(balance.available_usd)} available`);
    }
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
    const channelRows = (growthData.overview_channels ?? growthData.channels ?? []).map(channel => {
      const state = channel.mode === 'OFF' ? 'Off' : paused ? 'Project paused'
        : channel.mode === 'RESEARCH_ONLY' ? 'Research only' : 'Enabled';
      const label = names[channel.platform] || channel.label || channel.platform;
      return `<button type="button" class="growth-channel task-channel" data-task-channel="${escapeHtml(channel.platform)}" aria-label="Manage ${escapeHtml(label)}"><span class="task-channel-icon" aria-hidden="true"></span><span><strong>${escapeHtml(label)}</strong><small>${escapeHtml(state)}</small></span><i aria-hidden="true">›</i></button>`;
    }).join('');
    const channelHtml = growthData.channels_state === 'UNAVAILABLE'
      ? '<p role="alert">Channel controls are unavailable. <button class="text-button" data-retry-channel-controls>Retry channel controls</button></p>'
      : channelRows || (growthData.channels_state === 'LOADING'
        ? '<p role="status">Reading channel controls…</p>' : '<p class="growth-no-data">Channel controls are not available.</p>');
    const channelGrid = $('growth-channels');
    if (channelGrid.dataset.channelCards !== channelHtml) {
      channelGrid.innerHTML = channelHtml; channelGrid.dataset.channelCards = channelHtml;
    }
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
        if (['TELEGRAM', 'INSTAGRAM'].includes(row.dataset.platform)) {
          window.dispatchEvent(new CustomEvent('partizan:manage-channel', { detail: { platform: row.dataset.platform } }));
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
    const focus = event.target.closest('[data-focus-channel]');
    if (focus && !['TELEGRAM', 'INSTAGRAM'].includes(focus.dataset.focusChannel)) $('design-channel-details').open = true;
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
  window.addEventListener('partizan:workspace-loading', event => {
    if (!event.detail?.refreshing || growthData?.project?.project_id !== event.detail.projectId) growthData = null;
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.accessLost && growthData?.project?.project_id === event.detail.projectId) growthData = null;
  });
  window.addEventListener('partizan:workspace-navigate', event => {
    const section = event.detail?.section;
    // Route restoration and background snapshots replay the bound tab controls.
    // They must not override the browser's own history/anchor scroll position.
    const previous = preserveSectionScroll;
    preserveSectionScroll = previous || event.detail?.scroll === false;
    try {
      if (section === 'review') showResult('review');
      else if (section === 'results') showResult('performance');
      else if (section === 'activity') showResult(event.detail.view === 'history' ? 'history' : 'progress');
      else if (section === 'strategy') showResult(event.detail.view === 'tests' ? 'tests' : 'research');
      else if (section === 'project') projectEntry.click();
      else if (['overview', 'channels', 'settings'].includes(section)) {
        document.querySelector(`.tab-button[data-tab="${section}"]`)?.click();
      }
    } finally {
      preserveSectionScroll = previous;
    }
  });
  const syncTelegramReview = () => {
    const target = document.querySelector('#discovery-activity-status [data-latest-search-review]');
    if (!target) return;
    const projectId = new URLSearchParams(location.search).get('project');
    const current = Boolean(projectId && actionProject === projectId);
    const loaded = current && actionRead.state === 'ready';
    const drafts = loaded ? actionRead.items.filter(action => action.platform === 'TELEGRAM') : [];
    const {ready, waiting, preview} = draftCounts(drafts);
    const message = loaded
      ? drafts.length ? [
        ready ? reviewText(
          `${ready} Telegram ${ready === 1 ? 'draft needs' : 'drafts need'} review now.`,
          `Готовы к согласованию в Telegram: ${ready}.`,
        ) : '',
        waiting ? reviewText(
          `${waiting} Telegram ${waiting === 1 ? 'draft cannot' : 'drafts cannot'} be sent. See the reason in the queue.`,
          `Пока нельзя отправить: ${waiting}. Причины указаны в очереди.`,
        ) : '',
        preview ? reviewText(
          `For preview only: ${preview}.`,
          `Только для просмотра: ${preview}.`,
        ) : '',
      ].filter(Boolean).join(' ') : 'No Telegram drafts need review right now.'
      : current && actionRead.state === 'unavailable' ? 'The current Review queue could not be read.' : '';
    const html = message ? `<div>
      <h3 data-i18n="Черновики Telegram">Telegram drafts</h3>
      <p data-activity-review-copy>${escapeHtml(message)}</p>
    </div>${drafts.length ? '<button type="button" class="button button-secondary" data-task-open-review>Open Review queue →</button>' : ''}` : '';
    if (target.innerHTML !== html) target.innerHTML = html;
    target.hidden = !message;
  };
  window.addEventListener('partizan:telegram-search-rendered', syncTelegramReview);
  const reviewText = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
  const isPreview = action => action.review_preview_only === true;
  const canReviewNow = action => !isPreview(action) && action.review_publish_allowed === true;
  const draftState = action => canReviewNow(action) ? 'ready' : isPreview(action) ? 'preview' : 'waiting';
  const draftCounts = drafts => {
    const counts = {ready:0, waiting:0, preview:0};
    for (const draft of drafts) counts[draftState(draft)]++;
    return counts;
  };
  const deliveryNotice = action => window.PartizanChannels?.deliveryNotice?.(action);
  const draftBlocker = action => deliveryNotice(action)
    || window.PartizanChannels?.reviewBlocker(action.review_blocker_code, action.review_group_reason, action.action_type);
  const groupLine = (action, title) => {
    const label = window.PartizanChannels?.groupLabel?.(action, title);
    return label ? `<small class="v5-group-label" data-i18n-ignore>${escapeHtml(label)}</small>` : '';
  };
  const draftType = (action, full = false) => {
    if (action.action_type === 'STANDALONE_POST') return reviewText(full ? 'Standalone group message' : 'Group message','Сообщение в группу');
    if (action.action_type !== 'REPLY') return reviewText('Comment','Комментарий');
    return action.platform === 'TELEGRAM' && action.review_only
      ? reviewText('Group reply','Ответ в группе') : reviewText('Reply','Ответ');
  };
  const draftButton = action => canReviewNow(action) ? reviewText('Review draft','Проверить текст')
    : isPreview(action) ? reviewText('Open draft','Открыть черновик') : reviewText('What blocks sending?','Что мешает отправке');
  const queueTitle = action => action.review_destination_title
    || (action.opportunity_title !== action.target_url && action.opportunity_title)
    || reviewText('Saved draft', 'Сохранённый черновик');
  const queueState = action => {
    if (canReviewNow(action) && action.platform === 'TELEGRAM' && action.review_restored === true)
      return ['Restored · confirm again', 'Из прошлого плана · подтвердите заново'];
    if (canReviewNow(action)) return ['Ready for your confirmation', 'Можно подтвердить отправку'];
    if (isPreview(action)) return ['Preview only', 'Только для просмотра'];
    const blocker = draftBlocker(action);
    if (blocker) return blocker.title;
    if (!action.review_blocker_code && !action.review_publish_blocker && action.review_only === true) {
      return ['Waiting for group access check', 'Ожидает проверки доступа к группе'];
    }
    return ['Setup required before sending', 'Перед отправкой нужна настройка'];
  };
  let reviewFilter = 'all';
  const toolbar = $('review-toolbar');
  const applyReviewFilter = () => {
    toolbar.querySelectorAll('[data-review-filter]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.reviewFilter === reviewFilter));
    });
    const cards = [...queue.querySelectorAll('[data-draft-state]')];
    for (const card of cards) card.hidden = reviewFilter !== 'all' && card.dataset.draftState !== reviewFilter;
    const empty = $('review-filter-empty');
    if (empty) {
      empty.hidden = cards.some(card => !card.hidden);
      empty.textContent = reviewFilter === 'ready'
        ? reviewText('No drafts are ready for confirmation.', 'Готовых к согласованию черновиков пока нет.')
        : reviewText('No drafts are waiting for checks.', 'Сейчас нет черновиков на проверке.');
    }
  };
  toolbar.addEventListener('click', event => {
    const button = event.target.closest('[data-review-filter]');
    if (!button) return;
    reviewFilter = button.dataset.reviewFilter;
    applyReviewFilter();
  });
  $('review-footer').querySelector('button').addEventListener('click', () => {
    resultsNav.querySelector('[data-design-result="history"]').click();
  });
  const draftStamp = action => {
    const prepared = action.prepared_at && new Date(action.prepared_at);
    return prepared && Number.isFinite(prepared.getTime()) ? prepared.toLocaleString(reviewText('en-GB','ru-RU'),
      {day:'numeric', month:'short', hour:'2-digit', minute:'2-digit', timeZone:'Europe/Moscow'}) + reviewText(' MSK',' МСК') : '';
  };
  const draftCard = action => {
    const ready = canReviewNow(action);
    const [state, translated] = queueState(action);
    const blocker = draftBlocker(action);
    const sender = blocker?.account ? '' : action.review_sender_label;
    const stamp = draftStamp(action);
    const type = draftType(action);
    const reason = blocker ? reviewText(...blocker.help) : reviewText(state, translated);
    return `<article class="task-queue-row" data-draft-state="${draftState(action)}">
      <div class="v5-draft-meta"><span data-i18n="${escapeHtml(translated)}">${escapeHtml(state)}</span><small>${escapeHtml(stamp)}</small></div>
      <div><strong data-i18n-ignore>${escapeHtml(queueTitle(action))}</strong>${groupLine(action, queueTitle(action))}<small>${action.platform === 'TELEGRAM' ? 'Telegram' : 'Reddit'} · ${type}</small></div>
      <blockquote data-i18n-ignore>${escapeHtml(action.content_text || reviewText('Text unavailable','Текст недоступен'))}</blockquote>
      <small>${reviewText('Sender','Отправитель')} · <b data-i18n-ignore>${escapeHtml(sender || reviewText('Not confirmed','Не подтверждён'))}</b></small>
      ${(!ready || deliveryNotice(action)) && reason !== reviewText(state,translated) ? `<p>${escapeHtml(reason)}</p>` : ''}
      <button class="button ${ready ? 'button-primary' : 'button-secondary'}" type="button" data-review-community-action="${escapeHtml(action.action_id)}">${draftButton(action)}</button>
    </article>`;
  };
  const renderReviewQueue = () => {
    const priority = {ready:0, waiting:1, preview:2};
    const rows = [...actionRead.items].sort((a, b) => priority[draftState(a)] - priority[draftState(b)]
      || String(b.prepared_at || '').localeCompare(String(a.prepared_at || '')));
    const badge = $('task-review-badge');
    const {ready, waiting, preview} = draftCounts(rows);
    const previewFilter = toolbar.querySelector('[data-review-filter=preview]');
    if (previewFilter) previewFilter.hidden = !preview;
    if (!preview && reviewFilter === 'preview') reviewFilter = 'all';
    badge.hidden = !ready; setText(badge, ready ? String(ready) : '');
    toolbar.hidden = $('review-footer').hidden = !rows.length;
    toolbar.querySelector('[data-task-channel]').hidden = !rows.some(row => row.platform === 'TELEGRAM');
    for (const [key,label] of Object.entries({
      all:reviewText('All','Все'),
      ready:reviewText('Ready','Готовы') + ' · ' + ready,
      waiting:reviewText('Waiting','На проверке') + ' · ' + waiting,
      preview:preview ? reviewText('Preview only','Для просмотра') + ' · ' + preview : '',
    })) setText(toolbar.querySelector(`[data-review-filter="${key}"]`), label);
    badge.title = rows.length ? reviewText(
      `${ready} ready, ${waiting} waiting` + (preview ? `, ${preview} for preview only` : ''),
      `Готовы: ${ready}, ожидают: ${waiting}` + (preview ? `, для просмотра: ${preview}` : ''),
    ) : '';
    homeReview.hidden = !rows.length;
    const first = rows[0], context = action => (action.platform === 'TELEGRAM' ? 'Telegram' : 'Reddit')
      + ' · ' + draftType(action, true)
      + (deliveryNotice(action) ? ' · ' + reviewText(...deliveryNotice(action).help)
        : isPreview(action) && draftBlocker(action) ? ' · ' + reviewText(...draftBlocker(action).title)
        : canReviewNow(action) ? reviewText(' · Not sent',' · Не отправлено') : reviewText(' · Confirmation unavailable',' · Согласование недоступно'));
    const button = $('workspace-next-review-open');
    if (first) {
      const state = canReviewNow(first) ? reviewText('Needs your review', 'На согласование') : reviewText(...queueState(first));
      homeReview.dataset.reviewReady = String(canReviewNow(first));
      homeReview.setAttribute('aria-label', state);
      const counts = [
        ready && reviewText(`Ready for review · ${ready}`, `На согласование · ${ready}`),
        waiting && reviewText(`Waiting · ${waiting}`, `На проверке · ${waiting}`),
        preview && reviewText(`Preview only · ${preview}`, `Для просмотра · ${preview}`),
      ].filter(Boolean);
      setText($('workspace-next-review-label'), canReviewNow(first) ? counts.join('   •   ') : state);
      setText($('workspace-next-review-title'), queueTitle(first));
      const group = window.PartizanChannels?.groupLabel?.(first, queueTitle(first));
      setText($('workspace-next-review-context'), [group, context(first)].filter(Boolean).join(' · '));
      setText(button, draftButton(first));
      button.dataset.reviewCommunityAction = first.action_id;
    } else {
      delete homeReview.dataset.reviewReady;
      delete button.dataset.reviewCommunityAction;
      homeReview.removeAttribute('aria-label');
      for (const key of ['label', 'title', 'context']) setText($('workspace-next-review-' + key), '');
    }
    const html = rows.length ? rows.map(draftCard).join('') + '<p id="review-filter-empty" role="status" hidden></p>'
      : actionRead.state === 'loading' ? '<p role="status">Reading drafts…</p>'
        : actionRead.state === 'unavailable' ? '<p role="status">Drafts could not be read.</p><button class="ws-text-link" type="button" data-task-retry-drafts>Try again</button>'
          : '<strong>No drafts need your review</strong><p>New drafts will appear here. Saved drafts and previous decisions stay in Activity history.</p><button class="ws-text-link" type="button" data-task-search-details>View latest search →</button>';
    if (html !== reviewQueueMarkup) {
      reviewQueueMarkup = html;
      queue.innerHTML = html;
    }
    queue.classList.toggle('v5-drafts', Boolean(rows.length));
    const previous = actionRead.previous || [];
    archivedDrafts.hidden = !previous.length;
    if (!previous.length) archivedDrafts.open = false;
    const pending = previous.filter(action => action.action_status === 'APPROVED' && deliveryNotice(action)).length;
    const archive = previous.length ? `<summary>${reviewText('Drafts from previous plans','Черновики прошлых планов')} · ${previous.length}${pending
      ? reviewText(' · No publication confirmed for ', ' · Без подтверждения отправки · ') + pending : ''}</summary>
      <p>${reviewText('These drafts are saved for reference. They cannot be sent.', 'Эти черновики сохранены для просмотра. Отправка недоступна.')}</p>
      ${previous.map(action => {
        const notice = deliveryNotice(action);
        const title = window.PartizanChannels?.actionDestinationName(action, actionProject) || queueTitle(action);
        return `<div class="task-queue-row">
        <div><strong data-i18n-ignore>${escapeHtml(title)}</strong>
        ${groupLine(action, title)}
        ${notice ? `<small class="delivery-note">${escapeHtml(reviewText(...notice.title))}${action.delivery_status === 'NOT_SENT' && !notice.uncertain ? '' : ' · ' + escapeHtml(reviewText(...notice.help))}</small>` : ''}
        <small>${action.review_archived ? draftType(action) + ' · ' : ''}${escapeHtml(draftStamp(action))}</small></div>
        <button type="button" class="ws-text-link" data-review-community-action="${escapeHtml(action.action_id)}">${action.review_close_allowed && !notice?.uncertain
          ? reviewText('Review status','Проверить статус') : reviewText('View draft','Посмотреть черновик')}</button>
      </div>`; }).join('')}` : '';
    if (reviewArchiveMarkup !== archive) {
      reviewArchiveMarkup = archive;
      archivedDrafts.innerHTML = archive;
    }
    applyReviewFilter();
    syncTelegramReview();
  };
  window.addEventListener('partizan:languagechange', () => { renderReviewQueue(); syncTabs(); });
  window.addEventListener('partizan:community-actions-rendered', event => {
    const {projectId, state, actions} = event.detail || {};
    const currentProject = new URLSearchParams(location.search).get('project');
    if (projectId && currentProject === projectId) {
      actionProject = projectId;
      const pending = (actions || []).filter(action => ['PREPARED', 'APPROVED'].includes(action.action_status));
      actionRead = {state,
        items:pending.filter(action => action.saved_from_previous_plan !== true
          && (action.review_queue_eligible === true || (action.review_queue_eligible == null && action.review_publish_allowed === true))),
        previous:(actions || []).filter(action => action.saved_from_previous_plan === true
          && (['PREPARED', 'APPROVED'].includes(action.action_status)
            || (action.action_status === 'SKIPPED' && action.review_archived === true)))
          .sort((a,b) => (Date.parse(b.prepared_at) || 0) - (Date.parse(a.prepared_at) || 0)),
      };
      renderReviewQueue();
    }
    syncSummary();
  });
  window.addEventListener('partizan:workspace-loading', event => {
    if (actionProject !== event.detail?.projectId || !actionProject) {
      reviewFilter = 'all';
      actionRead = {state:'loading', items:[]}; actionProject = null; renderReviewQueue();
    }
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.accessLost && actionProject === event.detail.projectId) {
      reviewFilter = 'all';
      actionProject = null;
      actionRead = {state:'unavailable', items:[]};
      renderReviewQueue();
    }
  });
  window.addEventListener('partizan:workspace-navigate', () => toggleMore(false));
  document.querySelectorAll('[data-workspace-section]:not(.ws-section-button)').forEach(button => {
    button.addEventListener('click', () => window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {
      detail:{section:button.dataset.workspaceSection},
    })));
  });
  document.addEventListener('click', e => {
    if (!nav.contains(e.target) && nav.classList.contains('task-menu-open')) toggleMore(false);
    const channel = e.target.closest('[data-task-channel]');
    if (channel) {
      nav.querySelector('[data-tab="channels"]').click();
      Array.from(document.querySelectorAll('[data-design-manage]'))
        .find(button => button.dataset.designManage === channel.dataset.taskChannel)?.click();
    }
    const search = e.target.closest('[data-task-search-details]');
    if (search && !growthData?.performance?.periods?.['7']?.acquisition) showResult('progress');
    if (e.target.closest('[data-task-open-review]')) routeButtons[0].click();
  });
  nav.addEventListener('click', e => {
    const button = e.target.closest('button');
    if (!button || button === more) return;
    toggleMore(false);
  });
  // Wait until the delegated document handler has put the new section into
  // history. Resetting before the hash push would overwrite the previous
  // history entry's scroll position. No delayed scroll may race an anchor.
  window.addEventListener('click', e => {
    const button = e.target.closest('#workspace-navigation button');
    if (!button) return;
    if (routeButtons.includes(button) || button === projectEntry ||
        button.matches('.tab-button:not([data-workspace-internal-navigation]):not([data-project-navigation])')) {
      scrollToSectionStart();
    }
  });
  summaryObserver.observe(workspace, { attributes: true, attributeFilter: ['data-autopilot-status'] });
  organize(); syncSummary(); syncTabs(); syncChannels(); syncTelegramReview();
})();
