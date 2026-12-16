/* Period analysis is read-only and uses the owner-scoped workspace response. */
(() => {
  const root = document.getElementById('results-performance');
  if (!root) return;
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const tr = (en,ru) => document.documentElement.lang === 'ru' ? ru : en;
  const money = value => typeof value === 'number' && Number.isFinite(value)
    ? `$${value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: value > 0 && value < .01 ? 3 : 2 })}` : '—';
  const day = value => {
    const date = new Date(value);
    return value && Number.isFinite(date.getTime()) ? date.toLocaleDateString(tr('en-GB','ru-RU'), { day: 'numeric', month: 'short', timeZone: 'UTC' }) : tr('Unknown date','Дата неизвестна');
  };
  const safeUrl = value => {
    try { const url = new URL(value); return ['https:', 'http:'].includes(url.protocol) ? url.href : ''; } catch (_) { return ''; }
  };
  let snapshot = null, metric = 'customers', visible = 10;
  const currentProject = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  const costCard = $('results-llm-costs'), costContent = $('results-llm-costs-content');
  const activityPanel = root.closest('[data-tab-panel]'), workspace = $('workspace');
  const refreshStatus = $('results-refresh-status');
  const setRefreshStatus = (message = '') => {
    refreshStatus.textContent = message;
    refreshStatus.hidden = !message;
  };
  const tasks = new Map([
    ['DISCOVERY', ['Opportunity search','Поиск возможностей']], ['AUDIENCE', ['Audience analysis','Анализ аудитории']],
    ['DRAFTING', ['Draft preparation','Подготовка черновиков']], ['OTHER', ['Other recorded work','Другие учтённые задачи']],
  ]);
  let costProject = null, costReport = null, costRequest = null, costError = false, costDenied = false;
  const costsVisible = () => Boolean(costProject && costProject === currentProject() && !costDenied
    && !workspace.classList.contains('hidden') && !activityPanel.classList.contains('hidden')
    && !root.hasAttribute('data-design-hidden'));
  const clearCosts = () => {
    const request = costRequest;
    costRequest = null; costReport = null; costError = false;
    request?.abort();
    costCard.hidden = true;
    costContent.replaceChildren();
    costContent.setAttribute('aria-busy', 'false');
  };
  const costAmount = value => typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? (value > 0 && value < .000001 ? tr('<$0.000001','<0,000001 $') : new Intl.NumberFormat(tr('en-US','ru-RU'), { style:'currency',currency:'USD',minimumFractionDigits:2,maximumFractionDigits:6 }).format(value))
    : null;
  const estimate = row => {
    if (!row?.request_count) return tr('No data','Нет данных');
    const amount = costAmount(row.estimated_cost_usd);
    if (amount == null || !row.priced_request_count) return tr('Cost unavailable','Стоимость неизвестна');
    return amount + (row.priced_request_count < row.request_count ? tr(' (partial)',' (частично)') : '');
  };
  const counts = row => row?.request_count > 0 ? String(row.request_count) : '—';
  const reportDay = (row, label) => `<tr><th scope="row">${esc(label)}</th><td>${esc(counts(row))}</td><td>${esc(estimate(row))}</td></tr>`;
  const rowsFor = (rows, first, label) => `<table class="results-performance-table" aria-label="${esc(label)}"><thead><tr><th scope="col">${esc(first)}</th><th scope="col">${tr('Requests','Запросы')}</th><th scope="col">${tr('Estimated cost','Оценка стоимости')}</th></tr></thead><tbody>${rows}</tbody></table>`;
  const showCostReport = () => {
    const period = costReport?.periods?.[$('results-period').value];
    if (!period || !costsVisible()) return;
    const previousDay = costContent.querySelector('select')?.value;
    const daily = [...period.daily].reverse();
    const recorded = daily.filter(row => row.request_count > 0);
    const subtotal = estimate(period);
    costContent.innerHTML = recorded.length ? `
      <div class="results-chart-summary"><strong>${esc(subtotal)}</strong><span>${esc(tr(`${counts(period)} recorded requests`,`Учтённых запросов: ${counts(period)}`))} · ${esc(period.start)}–${esc(period.end)} · UTC</span></div>
      ${period.priced_request_count < period.request_count ? `<p class="results-performance-note">${esc(tr(`Cost is available for ${period.priced_request_count} of ${period.request_count} recorded requests.`,`Стоимость доступна для ${period.priced_request_count} из ${period.request_count} учтённых запросов.`))}</p>` : ''}
      <div class="results-llm-daily" role="region" aria-label="${tr('Daily LLM costs','Расходы на модели по дням')}" tabindex="0">${rowsFor(daily.map(row => reportDay(row, day(row.day))).join(''), tr('Day','День'), tr('Daily OpenAI costs, UTC','Расходы на OpenAI по дням, UTC'))}</div>
      <label class="results-llm-task-label">${tr('Task breakdown','Разбивка по задачам')}<select id="results-llm-day">${recorded.map(row => `<option value="${esc(row.day)}">${esc(day(row.day))}</option>`).join('')}</select></label>
      <div id="results-llm-tasks"></div>
      <p class="results-performance-note">${tr('Dates without recorded requests show no data. Estimates cover recorded work and may not include all billed usage.','Для дней без учтённых запросов данных нет. Оценка относится к учтённой работе и может не включать все расходы по счетам.')}</p>`
      : `<p class="results-performance-empty">${tr('No daily LLM usage is recorded for this period.','За выбранный период нет записей об использовании моделей по дням.')}</p>`;
    if (!recorded.length) return;
    const picker = $('results-llm-day');
    if (recorded.some(row => row.day === previousDay)) picker.value = previousDay;
    const showTasks = () => {
      const row = recorded.find(item => item.day === picker.value);
      const breakdown = row?.by_task || [];
      $('results-llm-tasks').innerHTML = breakdown.length
        ? rowsFor(breakdown.map(item => reportDay(item, tr(...(tasks.get(item.task) || tasks.get('OTHER'))))).join(''), tr('Task','Задача'), tr('LLM costs by task','Расходы на модели по задачам'))
        : `<p class="results-performance-note">${tr('No task breakdown was recorded for this day.','За этот день разбивка по задачам не сохранена.')}</p>`;
    };
    picker.addEventListener('change', showTasks);
    showTasks();
  };
  const costLoadingMarkup = () => `<p class="results-performance-note" role="status">${tr('Reading daily LLM costs…','Загружаем расходы на модели по дням…')}</p>`;
  const costErrorMarkup = () => `<p class="results-performance-note" role="status">${tr('Daily LLM costs could not be read.','Не удалось загрузить расходы на модели по дням.')}</p><button type="button" class="text-button" data-retry-llm-costs>${tr('Retry','Повторить')}</button>`;
  const readCosts = async () => {
    const requestedProject = costProject;
    const request = new AbortController();
    costRequest = request;
    const current = () => request === costRequest && costProject === requestedProject && costsVisible();
    costContent.setAttribute('aria-busy', 'true');
    costContent.innerHTML = costLoadingMarkup();
    const timeout = window.setTimeout(() => request.abort(), 10000);
    try {
      const response = await fetch(`/customer/workspace/${encodeURIComponent(requestedProject)}/llm-costs`, {
        credentials: 'same-origin', cache: 'no-store', signal: request.signal,
      });
      if (!current()) return;
      if ([401, 403, 404].includes(response.status)) {
        costDenied = true;
        clearCosts();
        return;
      }
      if (!response.ok) throw new Error('LLM costs unavailable');
      const report = await response.json();
      if (!current()) return;
      if (report.timezone !== 'UTC' || !['7', '30'].every(days => Array.isArray(report.periods?.[days]?.daily)))
        throw new Error('Invalid LLM cost report');
      costReport = report;
      showCostReport();
    } catch (_) {
      if (!current()) return;
      costReport = null; costError = true;
      costContent.innerHTML = costErrorMarkup();
    } finally {
      window.clearTimeout(timeout);
      if (request === costRequest) {
        costRequest = null;
        costContent.setAttribute('aria-busy', 'false');
      }
    }
  };
  const syncCosts = () => {
    if (!costsVisible()) { clearCosts(); return; }
    costCard.hidden = false;
    if (!costRequest && !costReport && !costError) void readCosts();
  };
  costContent.addEventListener('click', event => {
    if (event.target.closest('[data-retry-llm-costs]')) { costError = false; syncCosts(); }
  });
  const costObserver = new MutationObserver(syncCosts);
  [workspace, activityPanel, root].forEach(node => costObserver.observe(node, {
    attributes: true, attributeFilter: ['class', 'data-design-hidden'],
  }));
  const render = () => {
    const payload = snapshot?.projectId === currentProject() ? snapshot.data : null;
    if (window.PartizanWorkspaceV3?.renderResults(payload, metric, visible)) return;
    $('results-chart-publications').hidden = true;
    if (metric === 'publications') metric = 'customers';
    const data = payload?.periods?.[$('results-period').value];
    const observed = data?.payment_state === 'OBSERVED';
    const costKnown = data?.spend_state === 'OBSERVED';
    $('results-period').disabled = !payload;
    $('results-period-dates').textContent = data ? `${day(data.start)}–${day(data.end)} ${String(data.end).slice(0, 4)} · UTC` : 'Results are not available yet';
    $('results-chart-customers').setAttribute('aria-pressed', String(metric === 'customers'));
    $('results-chart-spend').setAttribute('aria-pressed', String(metric === 'spend'));
    $('results-chart-total').textContent = metric === 'customers' ? (observed ? `${data.customers} customers` : '—') : money(costKnown ? data.spent_usd : null);
    $('results-chart-companion').textContent = metric === 'customers'
      ? (costKnown ? `${money(data.spent_usd)} spent in this period` : 'Period spend is not available')
      : (observed ? `${data.customers} customers in this period` : 'No payment data yet');
    const canPlot = metric === 'customers' ? observed : costKnown;
    $('results-chart-empty').hidden = canPlot;
    $('results-chart-empty').textContent = !data ? 'The latest results could not be read.' : metric === 'customers'
      ? 'No payment data yet. Results appear when attributed payments are recorded from your product.'
      : 'Daily costs are not available. Some expenses have no confirmed daily breakdown.';
    const days = canPlot && Array.isArray(data.daily) ? data.daily : [];
    const value = row => metric === 'customers' ? row.customers : row.spent_usd;
    const max = Math.max(1e-6, ...days.map(row => Number(value(row)) || 0));
    const bars = $('results-chart-bars'); bars.hidden = !canPlot;
    bars.classList.toggle('results-chart-dense', days.length > 7);
    bars.setAttribute('aria-label', `${metric === 'customers' ? 'Customers' : 'Spend, USD'} by day, UTC`);
    bars.innerHTML = days.map((row, i) => {
      const n = Number(value(row)) || 0, label = metric === 'customers' ? String(n) : money(n);
      const tick = days.length <= 7 || [0, 10, 20, days.length - 1].includes(i);
      return `<div class="results-chart-day"><b>${days.length <= 7 ? esc(label) : ''}</b><i style="height:${Math.max(0, n / max * 120)}px" aria-hidden="true"></i><span class="results-chart-a11y">${esc(day(row.day))}: ${esc(label)}</span>${tick ? `<span class="results-chart-tick">${esc(day(row.day))}</span>` : ''}</div>`;
    }).join('');
    $('results-chart-note').textContent = metric === 'customers' ? 'First recorded payment per identified customer.' : 'Daily used funds, including Partizan fees.';
    const channels = Array.isArray(data?.channels) ? data.channels : [];
    const row = (name, spent, count, cpa, cls = '') => `<tr class="${cls}"><th scope="row">${esc(name)}</th><td>${esc(money(spent))}</td><td>${count == null ? '—' : esc(count)}</td><td>${esc(money(cpa))}</td></tr>`;
    const labels = { TELEGRAM: 'Telegram', REDDIT: 'Reddit', INSTAGRAM: 'Facebook & Instagram' };
    $('results-channel-rows').innerHTML = channels.map(c => row(labels[c.platform] || c.platform, c.spent_usd, c.customers, c.cost_per_customer_usd)).join('')
      + (data?.unassigned_spend_usd > 0 ? row('Unassigned spend', data.unassigned_spend_usd, null, null, 'results-unassigned') : '')
      + row('Total', data?.spent_usd, data?.customers, data?.cost_per_customer_usd, 'results-total');
    $('results-spend-note').textContent = costKnown
      ? 'Includes Partizan fees. Expenses without a verified channel stay in Unassigned spend.'
      : `Period costs need a confirmed dated breakdown. All-time spend${payload ? `: ${money(payload.all_time_spent_usd)}` : ''} remains on Home.`;
    const publications = Array.isArray(data?.publications) ? data.publications : [];
    $('results-publication-rows').innerHTML = publications.slice(0, visible).map((p, i) => {
      const url = safeUrl(p.target_url);
      return `<tr><td><strong>${esc(p.title)}</strong><small>${esc(labels[p.platform] || p.platform)} · Publication</small></td><td><span class="results-mobile-label">Published </span>${esc(day(p.published_at))}</td><td><span class="results-mobile-label">Customers </span>${p.customers == null ? '—' : esc(p.customers)}</td><td><button type="button" class="text-button" data-performance-detail="${i}" aria-expanded="false" aria-controls="results-publication-${i}">Details ↓</button></td></tr><tr id="results-publication-${i}" hidden><td colspan="4"><div class="results-publication-detail"><p>${esc(p.content_text || 'No text stored')}</p>${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">Publication target ↗</a>` : ''}<small>${p.customers == null ? 'No payment data yet' : `${esc(p.customers)} identified customers · First payment attributed to this publication`}</small></div></td></tr>`;
    }).join('');
    $('results-publications-empty').hidden = publications.length > 0;
    $('results-publications-empty').textContent = data ? 'No confirmed publications in this period. Publication date is separate from the first-payment date.' : 'Publication results are unavailable.';
    $('results-publication-coverage').textContent = data ? `${Math.min(visible, publications.length)} of ${data.publication_count} confirmed publications · ${observed ? `${publications.slice(0, visible).reduce((sum, p) => sum + (p.customers || 0), 0)} of ${data.customers} period customers linked to displayed publications` : 'No payment data yet'}` : '';
    $('results-more-publications').hidden = visible >= publications.length;
  };
  $('results-period').addEventListener('change', () => { visible = 10; render(); showCostReport(); });
  $('results-chart-customers').addEventListener('click', () => { metric = 'customers'; render(); });
  $('results-chart-publications').addEventListener('click', () => { metric = 'publications'; render(); });
  $('results-chart-spend').addEventListener('click', () => { metric = 'spend'; render(); });
  window.addEventListener('partizan:languagechange', () => {
    render();
    if (costReport) showCostReport();
    else if (costsVisible() && costRequest) costContent.innerHTML = costLoadingMarkup();
    else if (costsVisible() && costError) costContent.innerHTML = costErrorMarkup();
  });
  $('results-more-publications').addEventListener('click', () => { visible += 10; render(); });
  root.addEventListener('click', event => {
    const button = event.target.closest('[data-performance-detail]');
    if (!button) return;
    const detail = $(`results-publication-${button.dataset.performanceDetail}`);
    if (!detail) return;
    const open = detail.hidden; detail.hidden = !open;
    button.setAttribute('aria-expanded', String(open)); button.textContent = open ? 'Hide ↑' : 'Details ↓';
  });
  const clear = () => {
    snapshot = null; visible = 10;
    setRefreshStatus();
    costProject = null; costDenied = false; clearCosts();
    render();
  };
  $('project-switcher')?.addEventListener('change', clear, true);
  const isCurrentSnapshot = projectId => snapshot?.projectId === projectId && projectId === currentProject();
  window.addEventListener('partizan:workspace-loading', event => {
    const { projectId, refreshing } = event.detail || {};
    // A refresh can take seconds. Keep all parts of the same project's last
    // confirmed report together until we have the next response.
    if (!refreshing || !isCurrentSnapshot(projectId)) clear();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    const { projectId, accessLost } = event.detail || {};
    if (!isCurrentSnapshot(projectId)) return;
    if (accessLost) {
      clear();
    } else if (snapshot.data) {
      setRefreshStatus('Couldn’t refresh. Showing the last loaded results.');
    }
  });
  const receiveWorkspace = event => {
    const { projectId, data } = event.detail || {};
    if (!projectId || projectId !== currentProject() || data?.project?.project_id !== projectId) return;
    const renderer = window.PartizanWorkspaceV3?.renderResults;
    if (!isCurrentSnapshot(projectId) || snapshot.data !== data.performance || snapshot.renderer !== renderer) {
      snapshot = { projectId, data: data.performance, renderer };
      setRefreshStatus();
      render();
    }
    const nextCostProject = data.llm_costs_available === true ? projectId : null;
    if (costProject !== nextCostProject) {
      clearCosts();
      costDenied = false;
      costProject = nextCostProject;
    }
    syncCosts();
  };
  window.addEventListener('partizan:workspace-ready', receiveWorkspace);
  window.addEventListener('partizan:workspace-snapshot', receiveWorkspace);
  new MutationObserver(() => {
    if ($('workspace').classList.contains('hidden')) clear();
  }).observe(workspace, { attributes: true, attributeFilter: ['class'] });
  clear();
})();
