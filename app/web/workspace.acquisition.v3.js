/* Read-only v3 presentation. Mutations continue through the existing native controls. */
(() => {
  const $ = id => document.getElementById(id);
  if (!$('workspace')) return;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const localized = (en, ru) => window.PartizanLocale?.t(en, ru) ?? (document.documentElement.lang === 'ru' ? ru : en);
  const russianNumbers = () => document.documentElement.lang === 'ru';
  const dollars = {
    en: new Intl.NumberFormat('en-US', {style:'currency', currency:'USD', maximumFractionDigits:6}),
    ru: new Intl.NumberFormat('ru-RU', {style:'currency', currency:'USD', maximumFractionDigits:6}),
  };
  const money = value => {
    if (!Number.isFinite(value)) return '—';
    const formatter = russianNumbers() ? dollars.ru : dollars.en;
    return value > 0 && value < .000001 ? '<' + formatter.format(.000001) : formatter.format(value);
  };
  const isDetailRoute = path => /^(publication|channel|balance|measurement|profile)(?:\/|\?|$)/.test(path.replace(/^#\//,''));
  const text = (id, value) => { if ($(id) && (window.PartizanLocale?.originalText($(id)) ?? $(id).textContent) !== String(value)) $(id).textContent = value; };
  const name = platform => ({TELEGRAM:'Telegram', INSTAGRAM:'Meta', REDDIT:'Reddit', TIKTOK:'TikTok', UNASSIGNED:'Unassigned'}[platform] || platform);
  const date = (value, {utc = false} = {}) => {
    const d = new Date(value);
    const timeZone = utc ? 'UTC' : 'Europe/Moscow';
    if (!value || !Number.isFinite(d.getTime())) return russianNumbers() ? 'Дата неизвестна' : 'Date not recorded';
    return d.toLocaleString(russianNumbers() ? 'ru-RU' : 'en-GB', {dateStyle:'medium', timeStyle:'short', timeZone})
      + (utc ? ' UTC' : russianNumbers() ? ' МСК' : ' MSK');
  };
  const resultDate = value => date(value, {utc: true});
  const day = value => value ? String(value).slice(0, 10) : 'Unknown date';
  const url = value => { try {const u = new URL(value); return ['http:','https:'].includes(u.protocol) ? u.href : '';} catch (_) {return '';} };
  const project = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  let latest = null, lastProject = null, period = '7', applyingRoute = false;
  let activePublication = null, savedFocus = null, viewGeneration = 0;
  const nestedDetails = new Set();
  let detailOrigin = '#/overview', evidence = null, undatedExpanded = false;
  const current = () => latest?.projectId === project() ? latest.data : null;
  const selected = () => current()?.performance?.periods?.[period];
  const enabled = () => Boolean(selected()?.acquisition);
  const costLabel = a => a.kind === 'VISIT' ? 'Cost per recorded visit' : 'Cost per attributed result';
  const measurementText = a => {
    const source = `${a.definition} ${a.coverage_note}`;
    if (a.kind === 'WORK') return localized(source, 'График показывает подтверждённые публикации. По ним нельзя определить число привлечённых клиентов.');
    const definition = a.kind === 'VISIT'
      ? 'Считаем зарегистрированные переходы. Один человек может перейти по ссылке несколько раз.'
      : 'Для каждого аккаунта учитывается первое событие этого типа с атрибуцией к проекту.';
    const coverage = 'Ноль означает, что за период нет записанных событий. Атрибуция сама по себе не подтверждает, что событие произошло благодаря публикации.';
    const costs = a.coverage_note?.includes('Costs and measurement coverage differ')
      ? ' Стоимость результата недоступна: расходы и события относятся к разным наборам каналов.' : '';
    return localized(source, definition + ' ' + coverage + costs);
  };
  const navigate = (section, extra = {}) => window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section, ...extra}}));
  const setHash = path => {
    if (!enabled() || applyingRoute) return;
    const next = `#/${path}?period=${period}`;
    if (location.hash !== next) {
      if (isDetailRoute(path)) {
        if (dialog.open && isDetailRoute(location.hash)) nestedDetails.add(next);
        else {
          nestedDetails.delete(next);
          detailOrigin = isDetailRoute(location.hash) ? '#/overview' : location.hash || '#/overview';
        }
      }
      location.hash = next;
    }
  };

  const dialog = document.createElement('dialog'); dialog.id = 'workspace-evidence-dialog';
  dialog.className = 'workspace-evidence-dialog'; dialog.setAttribute('aria-labelledby', 'workspace-evidence-title');
  document.body.append(dialog);
  let disposeProfiles;
  const resetDetail = () => {
    viewGeneration++;
    disposeProfiles?.();
    disposeProfiles = null;
  };
  const close = () => {resetDetail();if (dialog.open) dialog.close(); activePublication = null; savedFocus?.focus?.({preventScroll:true});};
  const closeRoute = () => {
    close(); const origin = detailOrigin.split('?')[0] + '?period=' + period;
    history.replaceState({},'',location.pathname+location.search+origin); applyRoute();
  };
  const show = (title, body) => {
    resetDetail();
    if (!dialog.open) savedFocus = document.activeElement;
    dialog.innerHTML = `<header><div>${nestedDetails.has(location.hash) ? '<button class="text-button" data-v3-back type="button">← Back</button>' : ''}<h2 id="workspace-evidence-title">${esc(title)}</h2></div><button type="button" data-v3-close aria-label="Close details">×</button></header><div class="workspace-evidence-body">${body}</div>`;
    if (!dialog.open) dialog.showModal();
  };
  const definition = (label, value) => `<div><dt>${esc(label)}</dt><dd>${esc(value || 'Not recorded')}</dd></div>`;
  const publication = id => {
    const p = selected()?.publications?.find(row => row.action_id === id);
    if (!p) {show('Record unavailable', '<p>This publication is not in the retained results for this period. Open Activity for the saved action history.</p>'); return;}
    activePublication = id;
    const basis = p.preparation_basis, target = url(p.target_url), output = url(p.published_url), a = selected().acquisition;
    show(p.title, `<p class="v3-meta">${esc(name(p.platform))} · Confirmed publication · ${esc(resultDate(p.published_at))}</p>
      <section class="v3-published-content"><h3>Published content</h3><blockquote>${esc(p.content_text || 'No saved text')}</blockquote>
      ${output ? `<p><a href="${esc(output)}" target="_blank" rel="noopener noreferrer">${esc(localized('Open publication ↗', 'Открыть публикацию ↗'))}</a></p>` : ''}
      ${target ? `<a href="${esc(target)}" target="_blank" rel="noopener noreferrer">Original discussion or destination ↗</a>` : '<p>No original destination link was saved.</p>'}</section>
      ${p.content_text?.trim() ? `<button class="text-button" type="button" data-rate-publication="${esc(p.action_id)}" data-rating-project="${esc(project())}">Rate publication</button>` : ''}
      <h3>Why this placement</h3><dl class="v3-facts">${definition('Original context', p.context_text)}
      ${definition('Placement reason', basis?.placement_explanation || (/observed audience evidence|confidence=|fit=/i.test(basis?.placement_reason || '') ? 'A readable audience-fit explanation was not retained at preparation.' : basis?.placement_reason))}${definition('Prepared approach', basis?.approach?.hypothesis)}</dl>
      <h3>Historical product and approach</h3>${basis ? `<p class="v3-meta">Captured at preparation · ${esc(resultDate(basis.prepared_at))} · revision ${esc(String(basis.product_revision_id || '').slice(0, 12))}</p>
      <details><summary>Preserved product understanding</summary><dl class="v3-facts">${Object.entries(basis.product_facts || {}).filter(([,v]) => v != null && v !== '' && (!Array.isArray(v) || v.length)).map(([k,v]) => definition(k.replaceAll('_',' '), Array.isArray(v) ? v.join('; ') : v)).join('')}</dl></details>
      <details><summary>Preserved approach</summary><dl class="v3-facts">${definition('Hypothesis', basis.approach?.hypothesis)}${definition('Method', basis.approach?.tactic)}${definition('Steps', (basis.approach?.execution_steps || []).join('; '))}${definition('Success measure', basis.approach?.success_metric)}</dl></details><p class="v3-meta">Later product edits do not rewrite these snapshots.</p>`
      : '<p class="v3-unknown">A historical preparation snapshot was not recorded for this action. Today’s product or strategy is not substituted.</p>'}
      <h3>Measured results</h3><p>${a.kind === 'PAID' && p.customers != null ? `${esc(p.customers)} first attributed paying customers in the selected period. Attribution does not establish incremental impact.` : 'No publication-level acquisition result is established by these records. Channel events are not assigned to this publication.'}</p>
      <h3>Costs</h3><p>Shared research and channel costs are not arbitrarily assigned to a comment. Open the channel or spending history for the available breakdown.</p>
      <div class="v3-actions"><button class="text-button" data-v3-channel="${esc(p.platform)}">Channel results →</button><button class="text-button" data-v3-balance>Spending history →</button></div>`);
    $('workspace-evidence-title').setAttribute('data-i18n-ignore', '');
  };
  const channel = platform => {
    const p = selected(), a = p?.acquisition;
    if (!a) return;
    const financial = p.channels.find(c => c.platform === platform);
    const counted = a.kind === 'WORK' || a.measured_platforms.includes(platform);
    const count = counted ? a.channel_counts[platform] || 0 : null;
    const channelCost = a.kind !== 'WORK' && count > 0 && financial?.spent_usd != null ? financial.spent_usd / count : null;
    const pubs = p.publications.filter(row => row.platform === platform);
    show(`${name(platform)} results`, `<p class="v3-meta">${esc(p.start)}–${esc(p.end)} · UTC</p><div class="v3-metrics">${metric(a.label, count == null ? 'Not measured' : count)}${metric('Spent', money(financial?.spent_usd))}${metric(a.kind === 'WORK' ? 'Cost per customer' : costLabel(a), a.kind === 'WORK' ? 'Not measured' : money(channelCost))}</div>
      <p>${esc(measurementText(a))}</p><h3>Confirmed publications</h3>${pubs.length ? pubs.map(row => `<button class="v3-record" data-v3-publication="${esc(row.action_id)}"><strong>${esc(row.title)}</strong><span>${esc(resultDate(row.published_at))} →</span></button>`).join('') : '<p>No confirmed publication in this period.</p>'}
      <div class="v3-actions"><button class="text-button" data-v3-manage="${esc(platform)}">Channel settings →</button><button class="text-button" data-v3-balance>Spending history →</button></div>`);
  };
  const balance = () => {
    const data = current(); if (!data) return;
    const b = data.autopilot?.growth_balance || {}, performance = data.performance;
    const t = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
    const reconcile = [b.funded_usd, b.used_usd, b.reserved_usd, b.available_usd].every(Number.isFinite)
      && Math.abs(b.funded_usd - b.used_usd - b.reserved_usd - b.available_usd) < .000001;
    const target = Number.isFinite(data.target_max_cac) && data.target_max_cac > 0
      ? definition(t('Target cost per acquired customer', 'Целевая стоимость привлечения клиента'), money(data.target_max_cac)) : '';
    const receiptLabels = new Map([
      ['Confirmed funds added', 'Пополнение баланса'],
      ['Recorded service charge', 'Оплата услуг'],
      ['Settled dated cost, including allocated management fees where applicable', 'Подтверждённый расход с учётом применимой комиссии'],
    ]);
    const feeLabel = Number.isFinite(b.management_fee_pct)
      ? t(`Management fee · ${b.management_fee_pct}% of advertising spend`, `Комиссия за управление · ${b.management_fee_pct}% расходов на рекламу`)
      : t('Management fee', 'Комиссия за управление');
    const records = (performance?.spending_records || []).map(r => `<div class="v3-transaction"><div><strong>${esc(t(r.description, receiptLabels.get(r.description) ?? r.description))}</strong><small>${esc(date(r.occurred_at))}${r.platform?' · '+esc(name(r.platform)):''}</small></div><span>${r.kind === 'TOPUP'?'+':'−'}${esc(money(r.amount_usd))}</span></div>`).join('');
    const supportsLimit = Object.hasOwn(b, 'launch_limit_usd')
      && (b.launch_limit_usd === null || Number.isFinite(b.launch_limit_usd));
    const limit = supportsLimit ? `<section class="launch-limit-wallet"><h3>${t('Spending limit for this launch', 'Лимит расходов на запуск')}</h3>
      <dl class="v3-facts">${definition(t('Current limit','Текущий лимит'), b.launch_limit_usd === null ? t('Not set','Не установлен') : money(b.launch_limit_usd))}
      ${Number.isFinite(b.launch_limit_remaining_usd) ? definition(t('Remaining under the limit','Остаток лимита'), money(b.launch_limit_remaining_usd)) : ''}
      ${Number.isFinite(b.spendable_usd) ? definition(t('Available to spend now','Можно потратить сейчас'), money(b.spendable_usd)) : ''}</dl>
      ${b.launch_limit_reconciliation_required ? `<p role="status">${t('Paid actions are paused while provider charges are being reconciled.', 'Платные действия приостановлены на время сверки с площадкой.')} ${b.provider_excess_usd > 0 ? esc(t(`The provider reported ${money(b.provider_excess_usd)} above the authorized amount. This amount is excluded from your spend.`, `Площадка указала на ${money(b.provider_excess_usd)} больше согласованной суммы. Превышение исключено из ваших расходов.`)) : ''}</p>` : ''}
      <button type="button" class="text-button" data-v3-edit-limit>${b.launch_limit_usd === null ? t('Set limit','Установить лимит') : t('Change limit','Изменить лимит')}</button></section>` : '';
    show(t('Growth balance', 'Баланс проекта'), `<div class="v5-budget"><section><div class="v3-metrics">
      ${metric(t('Available', 'Доступно'),money(b.available_usd))}
      ${metric(t('Reserved · not spent', 'В резерве'),money(b.reserved_usd))}
      ${metric(t('Spent · all time', 'Потрачено за всё время'),money(b.used_usd))}</div>
      <p>${reconcile
        ? esc(t(`${money(b.funded_usd)} added = ${money(b.used_usd)} spent + ${money(b.reserved_usd)} reserved + ${money(b.available_usd)} available.`,
          `Внесено ${money(b.funded_usd)} = потрачено ${money(b.used_usd)} + в резерве ${money(b.reserved_usd)} + доступно ${money(b.available_usd)}.`))
        : `${t('Total deposits', 'Всего внесено')} · ${esc(money(b.funded_usd))}. ${t('The balance breakdown could not be reconciled.', 'Сверить итоговый баланс с расходами и резервом не удалось.')}`}</p>
      </section>${limit}
      <section><h3>${t('Paid-test permission', 'Разрешение на рекламные тесты')}</h3>
      <dl>${definition(t('Status', 'Статус'), $('paid-permission-state').textContent)}${target}</dl>
      <p>${esc($('funding-scope').textContent)}</p>
      <div class="v3-actions"><button class="button button-primary" type="button" data-v3-fund>${t('Add funds', 'Пополнить баланс')}</button>
      <button class="text-button" type="button" data-v3-permission>${t('Review permission →', 'Проверить разрешение →')}</button></div>
      <details><summary>${t('What the project paid for', 'Из чего складываются расходы')}</summary><dl>
        ${definition(t('Advertising spend', 'Расходы на рекламу'), money(b.acquisition_spend_usd))}
        ${definition(feeLabel, money(b.management_fee_usd))}
        ${definition(t('Channel execution fees', 'Плата за действия в каналах'), money(b.execution_fee_usd))}</dl></details>
      </section><section class="v5-transactions"><h3>${t('Recorded transactions', 'История операций')}</h3>
      <p class="${performance?.spending_history_reconciled ? 'v3-meta' : 'v3-unknown'}">${performance?.spending_history_reconciled
        ? t('Dated expenses match total spend. Advertising costs include the allocated management fee.', 'Расходы по датам совпадают с итоговой суммой. В расходы на рекламу входит комиссия за управление.')
        : t('Dated transactions could not be reconciled with total spend.', 'Сверить операции с известной датой и общую сумму расходов не удалось.')}</p>
      ${records || `<p>${t('No matching transaction records are available.', 'Записей об операциях пока нет.')}</p>`}
      ${performance?.spending_history_truncated ? `<p>${t('Showing the 200 most recent available records.', 'Показаны 200 последних доступных записей.')}</p>` : ''}
      <details><summary>${t('More budget and payment controls', 'Бюджет и оплата')}</summary><button class="text-button" data-v3-native-budget>${t('Open budget settings →', 'Открыть настройки бюджета →')}</button></details></section></div>`);
  };

  window.addEventListener('partizan:languagechange', () => {
    if (dialog.open && dialog.querySelector('[data-v3-permission]')) balance();
  });

  const updateLimit = event => {
    const data = current();
    if (event.detail?.projectId !== project() || !data?.autopilot) return;
    data.autopilot.growth_balance = event.detail.balance;
    renderOverviewBudget(event.detail.balance);
    renderOwnerAction();
    if (dialog.open && dialog.querySelector('[data-v3-permission]')) balance();
  };
  window.addEventListener('partizan:spending-limit-saved', updateLimit);
  window.addEventListener('partizan:spending-limit-read', updateLimit);

  const profile = async () => {
    const requested=project();if(!current())return;
    show('Profile & stories', `
      <div data-telegram-stories data-i18n-ignore></div>
      <details class="profile-archive">
        <summary>${localized('Earlier profile versions', 'Предыдущие версии профиля')}</summary>
        <div data-profile-archive>Reading saved profile assets…</div>
      </details>`);
    const generation = viewGeneration;
    const active = () => project() === requested && current() && generation === viewGeneration && dialog.open;
    const archive = dialog.querySelector('[data-profile-archive]');
    disposeProfiles = window.PartizanStories.mount(dialog.querySelector('[data-telegram-stories]'),
      {projectId:requested, active, date, tr:localized, esc});
    const read=async path=>{const r=await fetch(path,{credentials:'same-origin'});if(!r.ok)throw new Error('Saved assets could not be read.');return r.json();};
    try{
      const path=`/customer/workspace/${encodeURIComponent(requested)}/telegram/profile-packs`;
      const raw=await read(path);if(!active())return;if(!Array.isArray(raw))throw new Error('Invalid saved-assets response');const packs=raw.filter(p=>String(p.project_id)===String(requested));
      const stories=await Promise.allSettled(packs.map(p=>read(path+'/'+encodeURIComponent(p.id)+'/story-publications')));
      if(!active())return;
      archive.innerHTML = `<p>Retained profile versions and up to 100 stories per profile. Saved applied/published states are shown as recorded; the current remote profile and story availability are not rechecked here.</p>`+
        (packs.length?packs.map((p,i)=>{
          const row=stories[i], items=row.status==='fulfilled'&&Array.isArray(row.value)?row.value.filter(x=>String(x.project_id)===String(requested)&&String(x.pack_id)===String(p.id)):null;
          const avatar=p.avatar?`<img class="v3-avatar" src="${path}/${encodeURIComponent(p.id)}/avatar" alt="Saved profile avatar">`:'';
          return `<section class="v3-profile-asset">${avatar}<h3>${esc(p.display_name||p.name||'Saved profile')}</h3><p class="v3-meta">${esc(p.status)} · ${esc(date(p.applied_at||p.updated_at||p.created_at))}</p><blockquote>${esc(p.bio||'No bio recorded')}</blockquote><p>Product entry: ${esc(p.cta_value||'Not recorded')}</p><h4>Stories</h4>${items===null?'<p>Saved stories could not be read. This is not evidence of an empty history.</p>':items.length?items.map(story=>`<div class="v3-story-asset"><strong>${esc(story.status)}</strong><p>${esc(story.caption||'No caption recorded')}</p>${story.image?`<img loading="lazy" class="v3-story-image" src="/customer/workspace/${encodeURIComponent(requested)}/telegram/story-publications/${encodeURIComponent(story.id)}/image" alt="Saved story visual">`:''}<small>${esc(date(story.published_at||story.created_at))}</small>${story.last_observed_at?`<p>Last observed: ${esc(date(story.last_observed_at))}</p>`:''}</div>`).join(''):'<p>No retained story publication for this profile.</p>'}</section>`;
        }).join(''):`<p>${localized('No earlier profile versions saved.', 'Предыдущих версий профиля нет.')}</p>`);
      archive.querySelectorAll('img').forEach(image=>image.addEventListener('error',()=>{image.hidden=true;}));
    }catch(_){
      if(active())archive.textContent=localized('Saved assets could not be read. Reopen to retry.', 'Не удалось загрузить архив. Откройте раздел ещё раз.');
    }
  };

  const measurement = () => {
    const p = selected(), a = p?.acquisition; if (!a) return;
    show('What can be measured', `<h3>${esc(a.kind === 'WORK' ? 'Confirmed work only' : a.label)}</h3><p>${esc(measurementText(a))}</p>
      <dl class="v3-facts">${definition('Period', `${p.start}–${p.end} · UTC`)}${definition('Measurement source', a.kind === 'WORK' ? 'Saved confirmed executions; no acquisition event count inferred' : 'Saved attributed analytics event records')}${definition('Last recorded acquisition event', date(a.last_event_at))}${definition('Observed channels', a.measured_platforms.map(name).join(', ') || 'Acquisition events not measured')}${definition('Cost method', 'Reconciled period costs divided by the selected recorded event count, only with matching measurement and spending coverage.')}</dl>
      <p>Optional tracking is not required to begin promotion. A publication count, a visit event, a bot start and a customer are different measures. No revenue or business-quality conclusion is drawn.</p>`);
  };
  function metric(label, value, note = '') {return `<div><span>${esc(label)}</span><strong>${esc(value)}</strong>${note?`<small>${esc(note)}</small>`:''}</div>`;}
  const compactStatus = () => {
    if (!enabled()) return;
    const root = $('growth-run-title')?.closest('.telegram-activity-card');
    const times = root?.querySelector('.telegram-activity-times'), details = root?.querySelector('.telegram-activity-details');
    if (times && details && times.parentElement !== details) details.querySelector('summary').after(times);
  };
  const homePeriod = () => {
    $('growth-period-control').hidden = false;
    $('growth-period-select').value = period;
  };
  function renderStrategy() {
    if (!enabled()) return;
    const activity = document.querySelector('[data-tab-panel="activity"]');
    let summary = $('workspace-strategy-summary');
    if (!summary) {
      summary = document.createElement('section'); summary.id = 'workspace-strategy-summary';
      summary.dataset.designGroup = 'research'; summary.className = 'v3-strategy-summary';
      summary.toggleAttribute('data-design-hidden', true); activity.prepend(summary);
    }
    const card = $('project-details-card');
    const saved = evidence?.projectId === project() ? evidence.data : card?.dataset.projectId === project() ? card.savedProductEvidence : null;
    const productFacts = saved?.product;
    const pending = saved?.pending?.status === 'PENDING' ? saved.pending : null;
    const legacy = /^Promoted asset:/i.test(productFacts?.description || '');
    const reviewed = productFacts?.status === 'CONFIRMED' && !legacy;
    const facts = reviewed ? productFacts : pending?.analysis || pending?.proposed || productFacts || {};
    const audience = [...(Array.isArray(facts.known_audience) ? facts.known_audience : facts.known_audience ? [facts.known_audience] : []), ...(facts.customer_hypotheses || [])];
    const hypotheses = [...new Set(audience)].filter(Boolean);
    const voice = saved?.voice?.versions?.find(v => v.status === 'ASSIGNED_VOICE' && v.source_matches_current_product);
    const basis = selected()?.publications?.find(p => p.preparation_basis)?.preparation_basis;
    const decisions = (current()?.autopilot?.recent_decisions || []).filter(d => d.kind === 'GROWTH_CONTROL' && ['SCALE','CONTINUE','MODIFY','STOP'].includes(d.decision) && !['FAILED','BLOCKED'].includes(d.outcome));
    const detail = (heading, body) => `<section><h3>${esc(heading)}</h3>${body}</section>`;
    const decisionLabels = {SCALE:localized('Scale','Масштабировать'),CONTINUE:localized('Continue','Продолжить'),MODIFY:localized('Modify','Изменить'),STOP:localized('Stop','Остановить')};
    summary.innerHTML = `<h2>The approach & its evidence</h2>
      <p class="v3-meta">${reviewed ? localized('Saved product understanding','Сохранённое описание продукта') : pending ? localized('Proposed understanding · waiting for your review','Предложенное описание · ожидает проверки') : localized('Product understanding needs review','Описание продукта требует проверки')}${saved?.product_revision_id ? localized(' · revision ',' · версия ')+esc(saved.product_revision_id.slice(0,12)) : ''}</p>
      ${!reviewed || saved?.dependent_research_status === 'REFRESH_REQUIRED' ? '<p class="v3-unknown">Review the product basis before treating the audience or approach below as current. Historical actions keep their own saved basis.</p>' : ''}
      ${detail('Product & value',`<p data-i18n-ignore>${esc(legacy && !pending ? current()?.project?.brief || localized('The saved legacy description needs review.','Прежнее описание требует проверки.') : facts.description || localized('No product description is available yet.','Описание продукта пока недоступно.'))}</p>`)}
      ${detail('Who we are looking for',hypotheses.length ? '<ul data-i18n-ignore>'+hypotheses.map(h=>`<li>${esc(h)}</li>`).join('')+'</ul><p class="v3-meta">'+localized('Product-derived hypotheses; customer response has not validated these segments.','Эти гипотезы основаны на описании продукта. Отклик клиентов пока их не подтвердил.')+'</p>' : '<p data-ui-copy>No specific audience hypothesis is saved. Review the product details to establish the basis for future research.</p>')}
      ${detail('Approach recorded for the latest available publication',basis ? `<p data-i18n-ignore>${esc(basis.approach?.hypothesis || localized('No hypothesis recorded','Гипотеза не сохранена'))}</p><p class="v3-meta">${localized('Historical preparation','Подход на момент подготовки')} · ${esc(date(basis.prepared_at))}. ${localized('This is not proof of today’s active strategy.','Эта запись не подтверждает текущую стратегию.')}</p>` : '<p data-ui-copy>No preparation approach was retained for these historical publications. A new strategy or learning is not inferred from their existence.</p>')}
      ${detail(localized('Next hypothesis','Следующая гипотеза'),`<p data-ui-copy>${localized('A confirmed next hypothesis with a success criterion and evaluation period is not available in these records.','В доступных записях нет подтверждённой следующей гипотезы с критерием успеха и сроком проверки.')}</p>`)}
      ${detail('Character & tone',voice ? `<p data-i18n-ignore>${esc(voice.character?.character_summary)}</p><p data-i18n-ignore>${esc(voice.character?.default_tone)}</p>` : '<p data-ui-copy>No current assigned writing style is recorded. Saved candidates and previous versions can be inspected in the product settings.</p>')}
      ${detail('Recorded learning decisions',decisions.length ? decisions.slice(0,5).map(d=>`<p><strong>${esc(decisionLabels[d.decision] || localized('Saved decision','Сохранённое решение'))}</strong> · <span data-i18n-ignore>${esc((d.reasons || []).map(reason=>window.PartizanLocale?.copy(reason) ?? reason).join('; '))}</span></p>`).join('') : '<p data-ui-copy>No retained learning decision explains a change of approach yet. Operational checks are shown in Activity.</p>')}
      ${detail('Still unknown',`<p data-ui-copy>${esc(selected().acquisition.kind === 'WORK' ? 'Customer response is not measured. Publications do not establish visits, bot starts or customers.' : 'Recorded attribution does not prove incremental impact or identify which audience hypothesis works best.')}</p>`)}
      <div class="v3-actions"><button class="text-button" data-v3-product>Review product & sources →</button><button class="text-button" data-v3-tests>Tests & learning →</button></div>`;
    for (const [node,label] of [[$('telegram-communities-panel'),'Saved communities & access evidence'],[document.querySelector('.research-card'),'Research archive · hypotheses and source diagnostics']]) {
      if (!node) continue;
      // The disclosure wrapper owns route visibility after this panel is moved.
      // A mask retained from its former top-level position would hide open contents.
      node.removeAttribute('data-design-hidden');
      if (node.closest('.v3-strategy-archive')) continue;
      const wrapper = document.createElement('details'); wrapper.className = 'v3-strategy-archive'; wrapper.dataset.designGroup = 'research';
      const title = document.createElement('summary'); title.textContent = label;
      node.before(wrapper); wrapper.append(title,node);
      wrapper.toggleAttribute('data-design-hidden', !/^#\/strategy(?:\?|$)/.test(location.hash));
    }
  }
  window.addEventListener('partizan:product-evidence-ready',event=>{
    if(event.detail?.projectId !== project())return;
    evidence=event.detail;renderStrategy();renderOwnerAction();
  });
  window.addEventListener('partizan:communities-rendered',renderStrategy);
  function outcomeMoney(value) {
    if (document.documentElement.lang !== 'ru' || !Number.isFinite(value)) return money(value);
    if (value > 0 && value < .000001) return '<0,000001 $';
    return new Intl.NumberFormat('ru-RU', {
      style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 6
    }).format(value);
  }
  function renderOverviewBudget(balance) {
    const limited = Number.isFinite(balance.launch_limit_usd);
    // The sidebar already shows the wallet. Keep distinct amounts and exceptions here.
    $('growth-budget-value').closest('.growth-budget').classList.toggle('wallet-duplicate',
      !limited && !balance.launch_limit_reconciliation_required && !balance.reserved_usd
      && Number.isFinite(balance.available_usd));
    const available = outcomeMoney(balance.available_usd);
    text('growth-budget-value', limited ? outcomeMoney(balance.spendable_usd) : available);
    text('growth-budget-title', limited
      ? localized('Available to use now', 'Можно использовать сейчас')
      : localized('Available balance', 'Доступный баланс'));
    const remaining = outcomeMoney(balance.launch_limit_remaining_usd);
    text('growth-balance-note', limited
      ? localized(`${available} in the wallet · ${remaining} left under the limit`, `${available} в кошельке · ${remaining} осталось по лимиту`)
      : balance.reserved_usd > 0
        ? localized(`${outcomeMoney(balance.reserved_usd)} reserved for pending work.`, `В резерве на начатые работы: ${outcomeMoney(balance.reserved_usd)}.`)
        : localized('Available in your project balance.', 'Доступно на балансе проекта.'));
    text('growth-balance-details', localized('Balance and transactions →', 'Баланс и операции →'));
  }
  function currentClarification() {
    const card = $('project-details-card');
    const saved = evidence?.projectId === project() ? evidence.data
      : card?.dataset.projectId === project() ? card.savedProductEvidence : null;
    return saved?.pending_review_current === true && saved.pending?.status === 'PENDING'
      ? saved.pending : null;
  }
  function renderOwnerAction() {
    const notice = $('workspace-owner-action'), review = $('workspace-next-review');
    const readyDraft = !review.hidden && review.dataset.reviewReady === 'true';
    const data = current();
    const active = data?.autopilot?.autopilot_status === 'ACTIVE';
    if (!active) { notice.hidden = true; return; }
    const card = $('growth-run-title')?.closest('.telegram-activity-card');
    const balance = data.autopilot.growth_balance || {};
    let action;
    if (balance.launch_limit_reconciliation_required) {
      action = {
        id: 'balance', title: localized('Paid actions are waiting for reconciliation', 'Платные действия ждут сверки'),
        copy: localized('Check the reported charges before making more funds available.', 'Посмотрите сведения о расходах перед пополнением.'),
        button: localized('Review wallet', 'Открыть кошелёк'),
      };
    } else if (Number.isFinite(balance.launch_limit_usd) && balance.launch_limit_remaining_usd === 0 && balance.available_usd > 0) {
      action = {
        id: 'limit', title: localized('Launch spending limit reached', 'Лимит расходов на запуск достигнут'),
        copy: localized('Funds remain in the wallet. The launch limit prevents new spending.', 'В кошельке есть средства. Лимит запуска ограничивает новые расходы.'),
        button: localized('Review spending limit', 'Посмотреть лимит'),
      };
    }
    if (!action && card?.dataset.projectId === project() && card?.dataset.activityState === 'ACTION_REQUIRED') {
      action = {
        id: 'telegram', title: localized('Reconnect Telegram', 'Переподключите Telegram'),
        copy: localized('Telegram needs a connected account for account-based activity.', 'Для действий от имени аккаунта нужно подключение к Telegram.'),
        button: localized('Open Telegram settings', 'Открыть настройки Telegram'),
      };
    }
    if (!action && !readyDraft && currentClarification()) {
      action = {
        id: 'product', title: localized('Product clarification ready for review', 'Уточнение продукта готово к проверке'),
        copy: localized('Review the prepared details to guide future search and writing.', 'Проверьте подготовленное описание для будущего поиска и публикаций.'),
        button: localized('Review clarification', 'Проверить уточнение'),
      };
    }
    notice.hidden = !action;
    if (!action) return;
    $('workspace-owner-action-open').dataset.ownerAction = action.id;
    text('workspace-owner-action-title', action.title);
    text('workspace-owner-action-copy', action.copy);
    text('workspace-owner-action-open', action.button);
  }
  function renderOverviewChannels(data) {
    const projected = window.PartizanChannels?.overview(data.project.project_id);
    const rows = projected ?? (data.overview_channels ?? data.channels ?? []).map(channel => ({
      platform: channel.platform, title: channel.label || name(channel.platform),
      status: channel.mode === 'OFF' ? localized('Off', 'Выключено') : localized('Checking status…', 'Проверяем статус…'),
    }));
    const cards = rows.map(({platform, title, status}) => {
      const label = localized(`Manage ${title}`, `Настроить ${title}`);
      return `<button class="growth-channel task-channel" type="button" aria-label="${esc(label)}" data-v3-manage="${esc(platform)}"><span class="task-channel-icon" aria-hidden="true"></span><span><strong>${esc(title)}</strong><small>${esc(status)}</small></span><i aria-hidden="true">›</i></button>`;
    }).join('');
    const channelHtml = data.channels_state === 'UNAVAILABLE'
      ? '<p role="alert">Channel controls are unavailable. Your results remain available. <button class="text-button" data-retry-channel-controls>Retry channel controls</button></p>'
      : cards || (!projected && data.channels_state === 'LOADING'
        ? '<p role="status">Reading channel controls…</p>' : '<p>No channel controls are available.</p>');
    const grid = $('growth-channels');
    if (grid.dataset.channelCards !== channelHtml) {
      grid.innerHTML = channelHtml;
      grid.dataset.channelCards = channelHtml;
    }
  }
  new MutationObserver(renderOwnerAction).observe($('workspace-next-review'), {
    attributes: true, attributeFilter: ['hidden', 'data-review-ready'],
  });
  window.addEventListener('partizan:telegram-search-rendered', renderOwnerAction);
  window.addEventListener('partizan:channel-overview-rendered', event => {
    const data = current();
    if (data && event.detail?.projectId === data.project.project_id) renderOverviewChannels(data);
  });
  function renderOutcome(p) {
    const hero = $('workspace-outcome-hero');
    const a = p.acquisition;
    hero.dataset.metricKind = a.kind;
    hero.toggleAttribute('data-empty-publications', p.publication_count === 0);
    text('workspace-outcome-heading', localized('Period summary', 'Итоги периода'));
    const format = new Intl.DateTimeFormat(document.documentElement.lang === 'ru' ? 'ru-RU' : 'en-GB', {
      day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC'
    });
    const first = new Date(p.start + 'T00:00:00Z'), last = new Date(p.end + 'T00:00:00Z');
    if (Number.isFinite(first.getTime()) && Number.isFinite(last.getTime())) {
      const range = format.formatRange ? format.formatRange(first, last) : format.format(first) + ' – ' + format.format(last);
      text('growth-period-label', range + ' · UTC');
    }
    const row = p.publications?.[0], receipt = $('workspace-outcome-receipt');
    const output = url(row?.published_url);
    const latestLabel = localized('Latest publication', 'Последняя публикация');
    const linkLabel = localized('Open publication ↗', 'Открыть публикацию ↗');
    const recordLabel = localized('Publication details →', 'Подробнее о публикации →');
    const stamp = row && new Date(row.published_at);
    const when = stamp && Number.isFinite(stamp.getTime()) ? format.format(stamp) + ' · UTC' : '';
    const receiptHtml = row
      ? `<div><span>${esc(latestLabel)} · ${esc(name(row.platform))} · ${esc(when)}</span><strong data-i18n-ignore>${esc(row.title)}</strong></div>` +
        (output ? `<a href="${esc(output)}" rel="noopener noreferrer" target="_blank">${esc(linkLabel)}</a>`
          : `<button type="button" data-v3-publication="${esc(row.action_id)}">${esc(recordLabel)}</button>`)
      : `<div><strong>${esc(p.publication_count !== 0
        ? localized('Publication details unavailable', 'Подробности публикаций недоступны')
        : localized('No confirmed publications in this period', 'За этот период подтверждённых публикаций нет'))}</strong></div>` +
        (p.publication_count === 0 && period === '7'
          ? `<button type="button" data-overview-month>${localized('View last 30 days →', 'Показать последние 30 дней →')}</button>` : '');
    if (receipt.dataset.rendered !== receiptHtml) {
      receipt.innerHTML = receiptHtml;
      receipt.dataset.rendered = receiptHtml;
    }
    receipt.hidden = false;
  }
  function clearOutcome() {
    const hero = $('workspace-outcome-hero');
    if (!hero.hasAttribute('data-metric-kind')) return;
    delete hero.dataset.metricKind;
    hero.removeAttribute('data-empty-publications');
    $('workspace-owner-action').hidden = true;
    for (const [field, label] of [['growth-customers','Paying customers'],['growth-spend','Total spent'],['growth-cac','Cost per customer']]) {
      $(field).previousElementSibling.textContent = label;
      text(field, '—');
    }
    text('growth-customers-note', 'No data yet');
    text('growth-cac-note', 'No data yet');
    text('growth-budget-value', '—');
    text('design-recent-title', 'No confirmed publications yet');
    text('design-recent-copy', 'Published messages will appear in Activity.');
    const receipt = $('workspace-outcome-receipt');
    receipt.hidden = true;
    receipt.replaceChildren();
    delete receipt.dataset.rendered;
    const tracking = $('workspace-outcome-tracking');
    tracking.hidden = true;
    hero.after(tracking);
    $('growth-budget-value').closest('.growth-budget').classList.remove('wallet-duplicate');
    $('growth-customers').closest('.growth-summary').classList.remove('has-long-amount');
    $('rc-period-context').hidden = true;
    $('growth-daily').replaceChildren();
    delete $('growth-daily').dataset.overviewKey;
    document.querySelector('[data-v3-publications-trend]').hidden = true;
    text('workspace-outcome-heading', localized('Performance', 'Показатели'));
    $('growth-measurement-summary')?.remove();
  }
  let searchEvent, actionEvents;
  function activityCutoffs() {
    const snapshot = Date.parse(current()?.performance?.as_of);
    const searchStamp = Date.parse(searchEvent?.projectId === project() ? searchEvent.asOf : '');
    const search = Number.isFinite(searchStamp) ? searchStamp : snapshot;
    const actionsStamp = Date.parse(actionEvents?.projectId === project() && actionEvents.state === 'ready' ? actionEvents.asOf : '');
    // The queue's HTTP Date has one-second precision. Without that header,
    // use the latest server snapshot, never the browser's wall clock.
    const actions = Number.isFinite(actionsStamp) ? actionsStamp + 999 : Math.max(...[snapshot, search].filter(Number.isFinite));
    return {snapshot, search, actions};
  }
  function renderTimeline() {
    const panel = $('activity-timeline');
    const report = selected();
    panel.hidden = !report;
    if (!report) return;
    // Each row uses a persisted timestamp. The History endpoint is a retained
    // action snapshot, not an event journal: never derive transition dates
    // (approval, rejection, etc.) from its current action status.
    const events = new Map();
    const {snapshot, search, actions} = activityCutoffs();
    // A tab can remain open across UTC midnight. Keep a single rolling 7/30
    // day window for Recent events, while each feed retains its own cutoff.
    const latestRead = Math.max(...[snapshot, search, actions].filter(Number.isFinite));
    const dayMs = 86400000;
    const end = Math.max(Date.parse(report.end + 'T00:00:00Z'), Math.floor(latestRead / dayMs) * dayMs);
    const start = end - (Number(period) - 1) * dayMs;
    function add(key, when, title, description, through = snapshot, group = null) {
      const time = new Date(when);
      if (!when || !Number.isFinite(time.getTime()) || !Number.isFinite(through)) return;
      if (time < start || time >= end + dayMs || time > through) return;
      if (!events.has(key)) events.set(key, {time, title, description, group});
    }
    const publication = localized('Published','Опубликовано');
    const actionKey = action => JSON.stringify([action.platform, action.action_id]);
    const posts = new Map((report.publications || []).map(post => [actionKey(post),post]));
    for (const [key,post] of posts) add('publication:'+key, post.published_at, publication, post.title || name(post.platform));
    if (actionEvents?.projectId === project() && actionEvents.state === 'ready') {
      for (const action of actionEvents.actions || []) {
        if (!action.action_id) continue;
        const key = actionKey(action);
        const title = posts.get(key)?.title || window.PartizanChannels?.actionDestinationName?.(action,project()) || name(action.platform);
        add('draft:'+key, action.prepared_at, localized('Draft prepared','Подготовлен черновик'), title, actions);
        // History's execution_at may be receipt creation rather than actual
        // publication time. Only the canonical Results rows can establish
        // a confirmed, dated publication.
        add('access:'+key, action.review_access_checked_at, localized('Access checked','Проверен доступ к площадке'), title, actions);
        add('observation:'+key, action.observation_checked_at, localized('Publication observation checked','Проверена публикация'), title, actions);
      }
    }
    const decisions = {
      LAUNCH:localized('Launch decision recorded','Записано решение о запуске'),
      PAID_ACTIVATION:localized('Paid activation check recorded','Записана проверка запуска рекламы'),
      GROWTH_CONTROL:localized('Growth decision recorded','Записано решение о продвижении'),
    };
    const outcomes = {
      SCALE:localized('Scale','Масштабировать'), CONTINUE:localized('Continue','Продолжить'),
      MODIFY:localized('Modify','Изменить'), STOP:localized('Stop','Остановить'),
      BLOCKED:localized('Blocked','Заблокировано'), FAILED:localized('Failed','Не удалось'),
      SKIPPED:localized('Skipped','Пропущено'),
      WAITING_APPROVAL:localized('Approval required','Требовалось согласование'),
      NOT_SENT:localized('No confirmed send','Отправка не подтверждена'),
    };
    for (const record of current()?.autopilot?.recent_decisions || []) {
      if (!decisions[record.kind]) continue;
      const stamp = record.recorded_at;
      const key = JSON.stringify([record.kind,stamp,record.outcome,record.decision,record.reasons]);
      // Only recognized user-facing states here: internal enums and detailed
      // diagnostics remain in the saved decision details.
      const state = outcomes[record.decision] || outcomes[record.outcome];
      // Reasons participate in matching, but may contain internal diagnostics.
      const group = state && JSON.stringify([record.kind, record.outcome, record.decision, record.reasons]);
      add('decision:'+key, stamp, decisions[record.kind], state || '', snapshot, group);
    }
    if (searchEvent?.projectId === project()) {
      const {completedAt, checked, attemptAt, attemptState, executionAt, executionState, executionReason, additionalStartedAt} = searchEvent;
      add('search:completed', completedAt, localized('Telegram opportunity check completed','Завершена проверка возможностей в Telegram'),
        Number.isInteger(checked) ? localized('Access checks · ','Проверок доступа · ') + checked : '', search);
      if (['FAILED','SEARCHING'].includes(attemptState) && Date.parse(attemptAt) !== Date.parse(completedAt))
        add('search:attempt', attemptAt, attemptState === 'FAILED'
          ? localized('Telegram search did not complete','Поиск в Telegram не завершён')
          : localized('Telegram search started','Начат поиск в Telegram'), '', search);
      add('search:additional', additionalStartedAt, localized('Additional community search started','Начат дополнительный поиск сообществ'), '', search);
      const skipped = {
        NO_OTHER_ELIGIBLE_TARGET: localized('An earlier action was pending. No other Telegram target qualified.', 'Предыдущее действие ожидало решения. Других подходящих целей в Telegram не было.'),
        GROUP_REVIEW_CHANGED: localized('The group or its review changed during preparation.', 'Во время подготовки изменились группа или статус согласования.'),
        NO_READABLE_CONTEXT: localized('The latest message had no usable text or photo.', 'В последнем сообщении не нашлось подходящего текста или фото.'),
        TELEGRAM_DRAFT_CAPACITY: localized('No free publication slot was confirmed.', 'Нет подтверждённого свободного места для публикации.'),
      };
      const explanation = executionState === 'NOT_SENT' ? skipped[executionReason] : '';
      const checkTitle = executionState === 'NOT_SENT' && ['NO_READABLE_CONTEXT','TELEGRAM_DRAFT_CAPACITY'].includes(executionReason)
        ? localized('Telegram draft skipped', 'Пропущена подготовка черновика в Telegram')
        : localized('Telegram publishing check recorded','Записана проверка отправки в Telegram');
      add('search:execution', executionAt, checkTitle, explanation || outcomes[executionState] || '', search);
    }
    const rows = [];
    for (const event of [...events.values()].sort((a,b) => b.time - a.time)) {
      const last = rows.at(-1);
      if (event.group && last?.group === event.group) last.earlier.push(event.time);
      else rows.push({...event, earlier:[]});
    }
    const timestamp = time => `<time datetime="${time.toISOString()}">${esc(date(time))}</time>`;
    const row = event => {
      const count = event.earlier.length + 1;
      const repeats = event.earlier.length
        ? `<details><summary>${localized(`Repeated checks · ${count} total`, `Повторные проверки · всего ${count}`)}</summary>
          <div>${event.earlier.map(timestamp).join('')}</div></details>` : '';
      return `<li>${timestamp(event.time)}<strong>${esc(event.title)}</strong><span data-i18n-ignore>${esc(event.description)}</span>${repeats}</li>`;
    };
    const initial = rows.slice(0,8).map(row).join('') || `<li>${localized('No dated events available for this period.', 'За выбранный период нет событий с известной датой.')}</li>`;
    const more = rows.length > 8 ? `<summary>${esc(localized(`Show other available events (${rows.length - 8})`,`Другие сохранённые события (${rows.length - 8})`))}</summary><ol>${rows.slice(8).map(row).join('')}</ol>` : '';
    const note = localized(
      'Available events with dates. Times are in Moscow, days follow UTC. Search and drafts update separately from the publication report.',
      'Показаны события с известной датой. Время московское, границы дней по UTC. Поиск и черновики обновляются отдельно от отчёта о публикациях.'
    );
    const html = JSON.stringify([initial,more,note]);
    if (panel.timelineMarkup !== html) {
      panel.querySelector(':scope > ol').innerHTML = initial;
      let details = panel.querySelector(':scope > details');
      if (!details) { details=document.createElement('details');panel.append(details); }
      details.hidden = !more;
      details.innerHTML = more;
      let coverage = panel.querySelector('.activity-timeline-coverage');
      if (!coverage) { coverage=document.createElement('p');coverage.className='v3-meta activity-timeline-coverage';panel.append(coverage); }
      coverage.textContent = note;
      panel.timelineMarkup = html;
    }
  }
  window.addEventListener('partizan:telegram-search-rendered', event => {
    if (event.detail?.projectId !== project()) return;
    searchEvent = event.detail;
    renderTimeline();
    filterHistory();
  });
  window.addEventListener('partizan:community-actions-rendered', event => {
    if (event.detail?.projectId !== project()) return;
    actionEvents = event.detail;
    renderTimeline();
  });

  function renderHome(data) {
    const id = data?.project?.project_id;
    if (!id || id !== project()) return false;
    if (!data?.performance?.periods?.[period]?.acquisition) {
      if (current()) clear();
      return false;
    }
    if (lastProject && lastProject !== id) {period='7'; close(); history.replaceState({},'',location.pathname+location.search+'#/overview?period=7');}
    lastProject=id; latest={projectId:id,data};
    const p = selected(), a = p.acquisition, b = data.autopilot?.growth_balance || {};
    homePeriod(); renderOutcome(p);
    renderTimeline();
    $('settings-shortcuts').hidden = false;
    $('settings-llm').hidden = data.llm_costs_available !== true;
    document.querySelectorAll('[data-report-period]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.reportPeriod === period));
    });
    const primary = $('growth-customers'), secondary = $('growth-cac');
    const labels = {WORK:'Публикации', VISIT:'Зарегистрированные переходы', PAID:'Платящие клиенты с атрибуцией',
      SIGNUP:'Первые регистрации с атрибуцией', BOT_START:'Первые запуски бота с атрибуцией'};
    primary.previousElementSibling.textContent = localized(a.label, labels[a.kind] || a.label);
    text('growth-customers', a.count); text('growth-customers-note', a.kind === 'WORK' ? 'Confirmed work, not acquired customers' : 'Recorded attributed events');
    $('growth-spend').previousElementSibling.textContent = localized('Spent in this period', 'Потрачено');
    text('growth-spend', outcomeMoney(p.spend_state === 'OBSERVED' ? p.spent_usd : null));
    secondary.previousElementSibling.textContent = a.kind === 'WORK'
      ? localized('Communities', 'Сообщества')
      : localized(costLabel(a), a.kind === 'VISIT' ? 'За переход' : 'За результат');
    text('growth-cac',a.kind === 'WORK' ? a.community_count ?? '—' : money(a.cost_per_result_usd));
    text('growth-cac-note',a.kind === 'WORK' ? 'Only identifiable community destinations' : 'Period spend ÷ recorded results');
    text('growth-tracking-note',measurementText(a));
    renderOverviewBudget(b);
    renderOwnerAction();
    text('growth-trend-title', localized(resultsMeasures[a.kind]?.title || 'Trend', resultsMeasures[a.kind]?.heading || 'Динамика'));
    let measured = $('growth-measurement-summary');
    if (!measured) {
      measured = document.createElement('div'); measured.id = 'growth-measurement-summary';
      measured.innerHTML = '<span></span><strong></strong><small></small>';
    }
    const lacksCustomerResults = a.kind === 'WORK';
    measured.querySelector('span').textContent = lacksCustomerResults ? localized('Customers acquired', 'Привлечённые клиенты') : localized('Confirmed publications', 'Публикации');
    measured.querySelector('strong').textContent = lacksCustomerResults
      ? localized('No data', 'Нет данных') : String(p.publication_count ?? '—');
    measured.querySelector('small').textContent = lacksCustomerResults ? 'Customers and CAC not measured' : 'Delivered';
    const summary = primary.closest('.growth-summary');
    summary.classList.toggle('has-long-amount', [$('growth-spend'), secondary].some(el => el.textContent.length > 8));
    if (lacksCustomerResults && summary.firstElementChild !== measured) summary.prepend(measured);
    if (!lacksCustomerResults && summary.lastElementChild !== measured) summary.append(measured);
    const tracking = $('workspace-outcome-tracking');
    if (tracking.parentElement !== summary.firstElementChild) summary.firstElementChild.append(tracking);
    tracking.hidden = false;
    const shortcut = document.querySelector('[data-v3-publications-trend]');
    shortcut.hidden = !publicationSeries(p).some(row => row.count > 0 && parseChartDay(row.day));
    shortcut.textContent = lacksCustomerResults
      ? localized('Explore in Results →', 'Подробнее в результатах →')
      : localized('Daily publications →', 'Публикации по дням →');
    const trendPeriod = document.querySelector('.growth-trend .growth-section-head > span');
    trendPeriod.textContent = localized('Last ' + period + ' days · UTC', period + ' дней · UTC');
    renderOverviewTrend(p);
    const pauseCopy=document.querySelector('.workspace-global-pause > span');if(pauseCopy)pauseCopy.textContent=localized('New automatic work is paused. Check Activity for any unfinished external work.', 'Новые автоматические действия приостановлены. Проверьте незавершённые действия в разделе «Активность».');
    const published = p.publications || [];
    text('design-recent-title',published[0]?.title || 'No confirmed publications in this period');
    text('design-recent-copy',published[0] ? resultDate(published[0].published_at) : 'A draft or queued task is not a completed publication.');
    $('growth-publication-details').hidden = !published.length;
    $('growth-publication-list').innerHTML = published.slice(0,3).map(row=>`<button class="v3-record" data-v3-publication="${esc(row.action_id)}"><strong>${esc(row.title)}</strong><span>${esc(resultDate(row.published_at))} →</span></button>`).join('');
    renderOverviewChannels(data);
    $('workspace-balance-entry').hidden=false; text('workspace-balance-entry',`${money(b.available_usd)} available ↗`);
    document.body.classList.add('workspace-v3');
    compactStatus();
    const savedWork=document.querySelector('.current-card');
    if(savedWork&&!savedWork.closest('.v3-progress-archive')){const archive=document.createElement('details');archive.className='v3-progress-archive design-disclosure';const label=document.createElement('summary');label.textContent='Saved actions & reviews';savedWork.before(archive);archive.append(label,savedWork);}
    renderStrategy();
    filterHistory();
    return true;
  }

  const resultsPlot = $('results-chart-bars');
  const resultsDaySelection = $('results-day-selection');
  const chartLocale = () => document.documentElement.lang === 'ru' ? 'ru-RU' : 'en-GB';
  const parseChartDay = iso => {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(iso)) return null;
    const parsed = new Date(iso + 'T00:00:00Z');
    return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0,10) === iso ? parsed : null;
  };
  const chartDateFormat = () => new Intl.DateTimeFormat(chartLocale(), {day:'numeric', month:'short', timeZone:'UTC'});
  const publicationSeries = p => {
    if (p.daily?.length && p.daily.every(row => Number.isInteger(row.confirmed_publications))) {
      return p.daily.map(row => ({day:row.day, count:row.confirmed_publications}));
    }
    // Older reports have a complete publication series only when work is the primary measure.
    return p.acquisition.kind === 'WORK' ? p.acquisition.daily || [] : [];
  };
  const resultsMeasures = {
    WORK: {title:'Publications over time', heading:'Публикации по дням', tab:'Публикации', unit:'publication', forms:['публикация','публикации','публикаций']},
    PAID: {title:'Attributed paying customers over time', heading:'Платящие клиенты по дням', tab:'Платящие клиенты', unit:'paying customer', forms:['платящий клиент','платящих клиента','платящих клиентов']},
    SIGNUP: {title:'Attributed signups over time', heading:'Регистрации по дням', tab:'Регистрации', unit:'signup', forms:['регистрация','регистрации','регистраций']},
    BOT_START: {title:'Attributed bot starts over time', heading:'Запуски бота по дням', tab:'Запуски бота', unit:'bot start', forms:['запуск бота','запуска бота','запусков бота']},
    VISIT: {title:'Recorded visits over time', heading:'Переходы по дням', tab:'Переходы', unit:'visit event', forms:['переход','перехода','переходов']},
  };
  const russianForms = new Intl.PluralRules('ru');
  const measureCount = (measure, count) => {
    if (!Number.isFinite(count)) return localized('No data','Нет данных');
    const form = russianForms.select(count);
    const ru = measure.forms[form === 'one' ? 0 : form === 'few' ? 1 : 2];
    return count + ' ' + localized(measure.unit + (count === 1 ? '' : 's'), ru);
  };
  // The range is local to this graph. Reading a day never changes the report period.
  function renderOverviewTrend(report) {
    const {acquisition} = report;
    const plot = $('growth-daily');
    const measure = resultsMeasures[acquisition.kind];
    const rows = acquisition.daily || [];
    const key = JSON.stringify([project(), period, chartLocale(), acquisition.kind, rows]);
    if (plot.dataset.overviewKey === key && plot.querySelector('.v5-plot')) return;
    plot.dataset.overviewKey = key;
    delete plot.dataset.signature;
    if (!measure || !rows.length || !rows.every(r => parseChartDay(r.day) && Number.isFinite(r.count))) {
      plot.textContent = localized('Daily data unavailable.', 'Нет разбивки по дням.');
      return;
    }
    const last = rows.length - 1;
    const max = Math.max(1, ...rows.map(r => r.count));
    const bars = acquisition.kind === 'WORK';
    const x = i => bars ? (i + .5) * 500 / rows.length : last ? i * 500 / last : 250;
    const y = i => 140 - 132 * rows[i].count / max;
    let path = 'M' + x(0) + ' ' + y(0);
    for (let i = 1; i <= last; i++) {
      const mid = (x(i - 1) + x(i)) / 2;
      path += ' C' + mid + ' ' + y(i - 1) + ' ' + mid + ' ' + y(i) + ' ' + x(i) + ' ' + y(i);
    }
    const dates = chartDateFormat();
    const ticks = rows.map((r, i) => {
      if (last > 6 && i !== last && (i % 7 || i > last - 4)) return '';
      return `<span style="left:${x(i)/5}%">${parseChartDay(r.day).getUTCDate()}</span>`;
    }).join('');
    plot.innerHTML = `
      <div class="v5-readout"><strong></strong><span></span>
        <button type="button" aria-label="${localized('Previous day','Предыдущий день')}" data-day-shift="-1">‹</button>
        <button type="button" aria-label="${localized('Next day','Следующий день')}" data-day-shift="1">›</button>
      </div>
      <div class="v5-plot">
        <svg aria-hidden="true" viewBox="0 0 500 144" preserveAspectRatio="none">
          <defs><linearGradient id="daily-tint" x2="0" y2="1">
            <stop stop-color="#36bb81" stop-opacity=".28"/><stop offset="1" stop-color="#36bb81" stop-opacity=".02"/>
          </linearGradient></defs>
          <path d="M0 8H500 M0 41H500 M0 74H500 M0 107H500 M0 140H500" stroke="#d8e6df" stroke-dasharray="3 4"/>
          ${bars ? rows.map((row,i) => {
            const width = Math.min(28, 325 / rows.length);
            return `<rect x="${x(i)-width/2}" y="${y(i)}" width="${width}" height="${140-y(i)}" rx="4" fill="#08795e"/>`;
          }).join('') : `<path d="${path} L${x(last)} 140 H${x(0)}Z" fill="url(#daily-tint)"/>
          <path d="${path}" stroke="#08775c" stroke-width="2.6" vector-effect="non-scaling-stroke" fill="none"/>`}
        </svg>
        <span class="v5-max">${max}</span><span class="v5-min">0</span>
        <i aria-hidden="true"></i>
        <input type="range" min="0" max="${last}" value="${last}" aria-label="${esc(localized('Inspect day, UTC','Выбрать день, UTC'))}">
      </div>
      <div class="v5-ticks" aria-hidden="true">${ticks}</div>
      <button type="button" class="text-button" data-v3-measurement>${localized('What is measured →','Как считаем →')}</button>`;
    const control = plot.querySelector('input');
    const marker = plot.querySelector('i');
    function inspect() {
      const i = control.valueAsNumber;
      const date = dates.format(parseChartDay(rows[i].day));
      const count = measureCount(measure, rows[i].count);
      plot.querySelector('strong').textContent = count;
      plot.querySelector('.v5-readout span').textContent = date;
      plot.querySelector('[data-day-shift="-1"]').disabled = i === 0;
      plot.querySelector('[data-day-shift="1"]').disabled = i === last;
      marker.style.left = x(i) / 5 + '%';
      marker.style.top = y(i) / 1.44 + '%';
      control.setAttribute('aria-valuetext', date + ' · ' + count);
    }
    plot.querySelectorAll('[data-day-shift]').forEach(button => button.addEventListener('click', () => {
      control.value = String(control.valueAsNumber + Number(button.dataset.dayShift));
      control.dispatchEvent(new Event('input', {bubbles:true}));
    }));
    control.addEventListener('input', inspect);
    control.addEventListener('pointermove', event => {
      if (event.pointerType !== 'mouse' || event.buttons) return;
      const box = control.getBoundingClientRect();
      if (!box.width) return;
      const fraction = (event.clientX - box.left) / box.width;
      control.value = String(bars ? Math.floor(fraction * rows.length) : Math.round(fraction * last));
      inspect();
    });
    inspect();
  }

  let selectedResultsDay = null;
  const plotDays = () => [...resultsPlot.querySelectorAll('button[data-results-day]')];
  const revealPlotDay = button => {
    if (!button || !resultsPlot.clientWidth) return;
    const visible = resultsPlot.getBoundingClientRect(), selected = button.getBoundingClientRect();
    if (selected.left < visible.left) resultsPlot.scrollLeft += selected.left - visible.left;
    else if (selected.right > visible.right) resultsPlot.scrollLeft += selected.right - visible.right;
  };
  const selectPlotDay = (button, {focus = false, reveal = true} = {}) => {
    if (!button) return;
    selectedResultsDay = button.dataset.resultsDay;
    const days = plotDays();
    days.forEach(choice => {
      choice.tabIndex = choice === button ? 0 : -1;
      choice.setAttribute('aria-checked', String(choice === button));
    });
    text('results-day-readout', button.getAttribute('aria-label'));
    $('results-day-previous').disabled = button === days[0];
    $('results-day-next').disabled = button === days.at(-1);
    if (focus) button.focus({preventScroll:true});
    if (reveal) revealPlotDay(button);
  };
  resultsPlot.addEventListener('click', event => {
    const button = event.target.closest('button[data-results-day]');
    if (button) selectPlotDay(button);
  });
  resultsDaySelection.addEventListener('click', event => {
    const step = event.target.closest('button');
    if (!step) return;
    const days = plotDays();
    const index = days.findIndex(choice => choice.dataset.resultsDay === selectedResultsDay);
    selectPlotDay(days[index + (step.id === 'results-day-next' ? 1 : -1)]);
  });
  resultsPlot.addEventListener('keydown', event => {
    const days = plotDays();
    const index = days.indexOf(event.target);
    if (index < 0) return;
    let next;
    switch (event.key) {
      case 'ArrowLeft': case 'ArrowUp': next = (index + days.length - 1) % days.length; break;
      case 'ArrowRight': case 'ArrowDown': next = (index + 1) % days.length; break;
      case 'Home': next = 0; break;
      case 'End': next = days.length - 1; break;
      default: return;
    }
    event.preventDefault();
    selectPlotDay(days[next], {focus:true});
  });
  const resetResultsPlot = () => {
    $('results-chart-scale').hidden = true;
    resultsPlot.classList.remove('results-chart-interactive','results-chart-dense');
    resultsPlot.setAttribute('role','img');
    resultsPlot.removeAttribute('aria-label');
    resultsPlot.removeAttribute('aria-describedby');
    resultsPlot.replaceChildren();
    resultsDaySelection.hidden = true;
    text('results-day-readout','');
  };
  const clearResultsPlot = () => {
    selectedResultsDay = null;
    if (resultsPlot.classList.contains('results-chart-interactive')) resetResultsPlot();
    text('results-chart-title','Acquisition over time');
  };
  const renderResultsPlot = (rows, measure, label, emptyMessage) => {
    const values = rows.flatMap(row => {
      const date = parseChartDay(row?.day);
      if (!date) return [];
      return [{...row, date, count:Number.isFinite(row.count) ? row.count : null}];
    });
    const restoreFocus = resultsPlot.contains(document.activeElement);
    const oldScroll = resultsPlot.scrollLeft;
    const plot = values.length > 0;
    resultsPlot.hidden = !plot;
    resultsDaySelection.hidden = !plot;
    $('results-chart-empty').hidden = plot;
    if (!plot) {
      text('results-chart-empty',emptyMessage);
      resetResultsPlot();
      return;
    }
    const dense = values.length > 7;
    resultsPlot.classList.add('results-chart-interactive');
    resultsPlot.classList.toggle('results-chart-dense',dense);
    resultsPlot.setAttribute('role','radiogroup');
    resultsPlot.setAttribute('aria-label',localized(`${label} by day, UTC`, `${label} по дням, UTC`));
    resultsPlot.setAttribute('aria-describedby','results-day-hint');
    const max = Math.max(...values.map(row => row.count || 0)) || 1;
    const scale = $('results-chart-scale');
    scale.hidden = false;
    scale.firstElementChild.textContent = measure ? String(max) : money(max);
    scale.lastElementChild.textContent = measure ? '0' : money(0);
    resultsPlot.dataset.measure = measure ? 'count' : 'spend';
    const dates = chartDateFormat();
    resultsPlot.innerHTML = values.map((row, i) => {
      const {day, date, count} = row;
      const dateLabel = dates.format(date);
      const value = measure ? measureCount(measure,count) : money(count);
      const detail = [dateLabel, value];
      if (measure !== resultsMeasures.WORK && Number.isFinite(row.publications)) detail.push(measureCount(resultsMeasures.WORK,row.publications));
      if (measure && Number.isFinite(row.spend)) detail.push(localized(`${money(row.spend)} spent`,`расходы ${money(row.spend)}`));
      const visibleValue = dense ? '' : `<b>${esc(measure ? count ?? '—' : value)}</b>`;
      const bar = count === null ? '' : `<i class="${count === 0 ? 'zero' : ''}" style="height:${Math.max(0, count / max * 120)}px"></i>`;
      const tick = !dense ? dateLabel : i === 0 || i === values.length - 1 || (i % 7 === 0 && i < values.length - 3) ? String(date.getUTCDate()) : '';
      return `<button type="button" class="results-chart-day" role="radio" data-results-day="${esc(day)}" aria-label="${esc(detail.join(' · '))}" aria-checked="false" tabindex="-1"><span class="results-day-plot" aria-hidden="true">${visibleValue}${bar}</span><span class="results-chart-tick" data-day-number="${date.getUTCDate()}" aria-hidden="true">${esc(tick)}</span></button>`;
    }).join('');
    resultsPlot.scrollLeft = oldScroll;
    const choices = plotDays();
    const selected = choices.find(button => button.dataset.resultsDay === selectedResultsDay);
    const lastActive = values.findLastIndex(row => row.count > 0);
    selectPlotDay(selected || choices.at(lastActive), {focus:restoreFocus});
  };

  function renderResults(payload, metricName, visible) {
    const p=payload?.periods?.[$('results-period').value], a=p?.acquisition;
    const context = $('rc-period-context');
    context.hidden = !a || a.kind !== 'WORK';
    context.textContent = context.hidden ? '' : localized(
      'This report shows publications. Customer count and cost per customer are unavailable.',
      'В отчёте видны публикации. Данных о числе и стоимости привлечённых клиентов нет.');
    if (!a) { clearResultsPlot(); return false; }
    period=$('results-period').value;
    if(current())renderHome(current());
    const spent=p.spend_state==='OBSERVED', count=a.count;
    const publications=publicationSeries(p);
    const separatePublications=a.kind!=='WORK' && publications.length>0;
    const showWork=a.kind==='WORK' || (metricName==='publications' && separatePublications);
    const showSpend=metricName==='spend';
    const measure=resultsMeasures[showWork?'WORK':a.kind] || {title:`${a.label} over time`, heading:'Результаты по дням', tab:'Результаты', unit:'result', forms:['результат','результата','результатов']};
    const primaryLabel=localized(a.kind==='WORK'?'Publications':a.label, resultsMeasures[a.kind]?.tab || 'Результаты');
    const chartLabel=showSpend?localized('Spend, USD','Расходы, USD'):showWork?localized('Publications','Публикации'):primaryLabel;
    $('results-period').disabled=false;
    text('results-period-dates',`${p.start}–${p.end} · UTC`);
    text('results-chart-title',showSpend?localized('Spend over time','Расходы по дням'):localized(measure.title,measure.heading));
    text('results-chart-customers',primaryLabel);
    text('results-chart-spend',localized('Spend','Расходы'));
    text('results-chart-publications',localized('Publications','Публикации'));
    text('results-day-hint',localized('Select a day on the chart','Выберите день на графике'));
    $('results-chart-customers').parentElement.setAttribute('aria-label',localized('Chart measure','Показатель графика'));
    $('results-day-previous').setAttribute('aria-label',localized('Previous day','Предыдущий день'));
    $('results-day-next').setAttribute('aria-label',localized('Next day','Следующий день'));
    $('results-chart-publications').hidden=!separatePublications;
    $('results-chart-customers').setAttribute('aria-pressed',String(!showSpend && !(showWork && separatePublications)));
    $('results-chart-publications').setAttribute('aria-pressed',String(!showSpend && showWork && separatePublications));
    $('results-chart-spend').setAttribute('aria-pressed',String(showSpend));
    const workCount=a.kind==='WORK' ? a.count : p.publication_count ?? a.publication_count;
    const total=showWork
      ? localized(`${workCount} confirmed publication${workCount === 1 ? '' : 's'}`,measureCount(measure,workCount))
      : localized(`${count} ${a.label.toLowerCase()}`,measureCount(measure,count));
    const periodSpend=spent
      ? localized(`${money(p.spent_usd)} spent in this period`,`Расходы за период · ${money(p.spent_usd)}`)
      : localized('Period spend unavailable','Данные о расходах за период недоступны');
    text('results-chart-total',showSpend?money(spent?p.spent_usd:null):total);
    text('results-chart-companion',showSpend?measureCount(resultsMeasures.WORK,workCount):periodSpend);
    let totals=$('results-acquisition-summary');
    if(!totals){totals=document.createElement('div');totals.id='results-acquisition-summary';totals.className='v3-metrics';const chart=$('results-performance').querySelector('.v5-results-chart');if(chart)chart.before(totals);else $('results-performance').querySelector('.results-performance-head').after(totals);}
    totals.innerHTML=metric(localized(a.label,resultsMeasures[a.kind]?.tab || 'Результаты'),count)+metric(localized('Spent','Потрачено'),money(spent?p.spent_usd:null))+metric(a.kind==='WORK'?localized('Communities with publications','Сообщества с публикациями'):localized(costLabel(a),a.kind==='VISIT'?'Цена перехода':'Цена результата'),a.kind==='WORK'?a.community_count??'—':money(a.cost_per_result_usd));
    if (p.meta_bot) {
      totals.insertAdjacentHTML('beforeend',
        metric(localized('Meta link visits', 'Переходы из Meta'), p.meta_bot.link_visits,
          localized('Recorded by Partizan campaign links.', 'По ссылкам кампаний Partizan.'))
        + metric(localized('Bot starts from Meta', 'Запуски бота из Meta'),
          p.meta_bot.confirmed_bot_starts ?? localized('Not connected', 'Нет подключения'),
          localized('Confirmed by the Telegram bot.', 'По данным Telegram-бота.')));
    }
    const dailySpend=new Map(spent?(p.daily||[]).map(row=>[row.day,row.spent_usd]):[]);
    const dailyWork=new Map(publications.map(row=>[row.day,row.count]));
    const series=showSpend?Array.from(dailySpend,([day,count])=>({day,count})):showWork?publications:a.daily||[];
    const values=series.map(row=>({...row, publications:dailyWork.get(row.day), spend:dailySpend.get(row.day)}));
    const noActivity=spent && values.length>0 && publications.length>0 && p.spent_usd===0 && workCount===0 && (showSpend || showWork);
    const emptyMessage=noActivity?localized('No publications or charges in this period yet.','За выбранный период публикаций и списаний пока нет.')
      :showSpend && !spent?localized('Daily costs are unavailable because the dated records do not reconcile to the canonical total.','Расходы по дням недоступны: сумма записей расходится с общим итогом.')
      :localized('No daily results were recorded in this period.','За выбранный период нет данных по дням.');
    renderResultsPlot(noActivity?[]:values,showSpend?null:measure,chartLabel,emptyMessage);
    text('results-chart-note',showSpend?localized('Dated used funds, including management fees allocated to provider costs.','Списания по датам с учётом комиссии Partizan.'):showWork?localized('Publications by confirmed publication date.','Публикации по дате подтверждённой отправки.'):measurementText(a));
    const headers=$('results-channel-rows').closest('table').querySelectorAll('thead th');headers[2].textContent=a.label;headers[3].textContent=a.kind==='WORK'?'Acquisition cost':'Cost per result';
    $('results-channel-rows').innerHTML=p.channels.map(c=>{
      const measured=a.kind==='WORK'||a.measured_platforms.includes(c.platform), n=measured?a.channel_counts[c.platform]||0:null;
      const cost=a.kind!=='WORK'&&n>0&&c.spent_usd!=null?c.spent_usd/n:null;
      return `<tr><th scope="row"><button class="text-button" data-v3-channel="${esc(c.platform)}">${esc(name(c.platform))} →</button></th><td>${esc(money(c.spent_usd))}</td><td>${n??'Not measured'}</td><td>${a.kind==='WORK'?'Not measured':esc(money(cost))}</td></tr>`;
    }).join('')+(p.unassigned_spend_usd>0?`<tr><th scope="row">Unassigned spend</th><td>${esc(money(p.unassigned_spend_usd))}</td><td>Not assigned</td><td>—</td></tr>`:'');
    text('results-spend-note',spent?localized('Period costs include fees. Acquisition costs are withheld where measurement and spending coverage differ.','Расходы за период включают комиссии. Стоимость результата не рассчитывается, если расходы и измеренные события охватывают разные каналы.'):localized(`Dated period costs are unavailable. Canonical all-time spend: ${money(payload.all_time_spent_usd)}.`,`Расходы с датой за период недоступны. Подтверждённые расходы за всё время: ${money(payload.all_time_spent_usd)}.`));
    const pubTable=$('results-publication-rows').closest('.results-performance-section');
    pubTable.classList.add('v5-published');
    pubTable.querySelector('h2').textContent='Confirmed publications';pubTable.querySelector('p').textContent='Open an item for its content, original context and historical preparation basis. Times are shown in UTC.';
    $('results-publication-rows').innerHTML=p.publications.slice(0,visible).map(row=>`<tr><td><strong>${esc(row.title)}</strong><small>${esc(name(row.platform))}</small></td><td>${esc(resultDate(row.published_at))}</td><td>${a.kind==='PAID'&&row.customers!=null?row.customers:'Not measured'}</td><td><button class="text-button" data-v3-publication="${esc(row.action_id)}">Details →</button></td></tr>`).join('');
    $('results-publications-empty').hidden=p.publications.length>0;
    text('results-publications-empty','No confirmed publications in this period. Drafts and attempts are not counted.');
    text('results-publication-coverage',localized(`${Math.min(visible,p.publications.length)} of ${p.publication_count} confirmed publications · Publication date and acquisition-event date are separate.`,`Показано ${Math.min(visible,p.publications.length)} из ${p.publication_count} подтверждённых публикаций · Дата публикации и дата события атрибуции могут различаться.`));
    $('results-more-publications').hidden=visible>=p.publications.length;
    const definitions=$('results-performance').querySelector('.results-performance-definitions');definitions.innerHTML=`<summary>Measurement definitions & coverage</summary><p>${esc(measurementText(a))}</p><button class="text-button" data-v3-measurement>What is measured →</button>`;
    return true;
  }

  const costs = $('results-llm-costs');
  if (costs) {
    const link = document.createElement('button');
    link.type = 'button'; link.className = 'ws-text-link task-llm'; link.textContent = 'LLM costs ↓';
    link.dataset.taskLlm = ''; link.hidden = true;
    $('results-performance').querySelector('.results-performance-head').append(link);
    new MutationObserver(() => { link.hidden = costs.hidden; if (costs.hidden) costs.open = false; })
      .observe(costs, {attributes:true, attributeFilter:['hidden']});
  }

  // All-time and undated views stay local to History until the report period changes.
  const historyFilters={status:'EXECUTED',days:null,platform:'ALL'};
  let historyPeriod = null;
  function setHistoryHeading(title, publishedOnly) {
    const heading = publishedOnly ? localized('Confirmed publications','Подтверждённые публикации')
      : localized('Comments & messages','Комментарии и сообщения');
    if (title && title.textContent !== heading) title.textContent = heading;
  }
  const filterHistory=()=>{
    if(!enabled())return;
    if (historyPeriod !== period) {
      historyPeriod = period;
      historyFilters.days = period;
    }
    let controls=$('workspace-history-filters');
    const inbox=$('community-action-inbox');if(!inbox)return;
    if(!controls){
      controls=document.createElement('div');controls.id='workspace-history-filters';controls.className='v3-history-filters';controls.dataset.designGroup='history';
      controls.innerHTML='<label>Status<select data-history-filter="status"><option value="ALL">All states</option><option value="EXECUTED">Confirmed published</option><option value="PREPARED">Prepared</option><option value="APPROVED">Approved</option><option value="FAILED">Failed</option><option value="SKIPPED">Skipped</option></select></label><label>Period<select data-history-filter="days"><option value="ALL">All retained history</option><option value="7">Last 7 days</option><option value="30">Last 30 days</option><option value="UNKNOWN">Date not recorded</option></select></label><label>Channel<select data-history-filter="platform"><option value="ALL">All channels</option><option value="TELEGRAM">Telegram</option><option value="REDDIT">Reddit</option><option value="INSTAGRAM">Meta</option><option value="TIKTOK">TikTok</option></select></label><span id="workspace-history-coverage" role="status"></span>';
      inbox.before(controls);
    }
    controls.querySelectorAll('[data-history-filter]').forEach(n=>n.value=historyFilters[n.dataset.historyFilter]);
    const publishedOnly = historyFilters.status === 'EXECUTED';
    const draftAdvice = inbox.querySelector('header');
    if (draftAdvice) draftAdvice.hidden = publishedOnly;
    const title = inbox.closest('.experiments-card')?.querySelector('.section-head h2');
    setHistoryHeading(title, publishedOnly);
    const cards=[...inbox.querySelectorAll('.community-action-card')];
    let shown=0;
    const {snapshot, actions} = activityCutoffs();
    const range=current()?.performance?.periods?.[historyFilters.days];
    const day = 86400000;
    const reportFrom=Date.parse(range?.start + 'T00:00:00Z');
    const reportUntil=Date.parse(range?.end + 'T00:00:00Z') + day;
    const draftUntil=(Math.floor(actions / day) + 1) * day;
    const draftFrom=draftUntil-Number(historyFilters.days)*day;
    for(const card of cards){
      const published = card.dataset.actionStatus === 'EXECUTED';
      const stamp=published?card.dataset.executedAt:card.dataset.preparedAt, time=stamp?new Date(stamp).getTime():NaN;
      const known=Number.isFinite(time);
      const inRange = published ? time>=reportFrom && time<reportUntil && time<=snapshot
        : time>=draftFrom && time<draftUntil && time<=actions;
      const visible=(historyFilters.status==='ALL'||card.dataset.actionStatus===historyFilters.status)
        &&(historyFilters.platform==='ALL'||card.dataset.platform===historyFilters.platform)
        &&(historyFilters.days==='ALL'||(historyFilters.days==='UNKNOWN'?!known:known&&inRange));
      card.hidden=!visible;shown+=visible?1:0;
    }
    inbox.querySelectorAll('.community-action-day').forEach(group=>{
      const rows=[...group.querySelectorAll('.community-action-card')];
      group.hidden=!rows.some(card=>!card.hidden);
      if(rows.length && rows.every(card=>!card.dataset.displayAt)) {
        let archive=group.querySelector('.v3-undated-archive');
        if(!archive){archive=document.createElement('details');archive.className='v3-undated-archive';const label=document.createElement('summary');label.textContent=`${rows.length} saved actions · date not recorded`;archive.append(label,...rows);group.querySelector('h4')?.remove();group.append(archive);archive.open=undatedExpanded;archive.addEventListener('toggle',()=>{if(archive.isConnected)undatedExpanded=archive.open;});}
        if(historyFilters.days==='UNKNOWN')archive.open=true;
      }
    });
    const empty = cards.length && !shown && publishedOnly;
    text('workspace-history-coverage',empty ? localized('No matching publications · UTC','По этим условиям публикаций нет · UTC') : localized(`Showing ${shown} of ${cards.length} saved actions · UTC`,`Показано ${shown} из ${cards.length} сохранённых действий · UTC`));
  };
  document.addEventListener('change', event => {
    const {historyFilter} = event.target.dataset;
    if (!historyFilter) return;
    historyFilters[historyFilter] = event.target.value;
    if (historyFilter === 'days' && ['7','30'].includes(event.target.value)) selectPeriod(event.target.value);
    filterHistory();
  });
  window.addEventListener('partizan:community-actions-rendered',filterHistory);

  const entry=document.createElement('button');entry.type='button';entry.id='workspace-balance-entry';entry.className='ws-section-button';entry.hidden=true;entry.dataset.v3Balance='';document.querySelector('.ws-account').append(entry);
  entry.addEventListener('click', () => {
    if (!enabled()) $('growth-balance-details').click();
  });
  function clear(){
    $('settings-shortcuts').hidden = true;
    $('activity-timeline').hidden = true;
    $('activity-timeline').querySelector(':scope > ol').replaceChildren();
    $('activity-timeline').querySelector(':scope > details')?.remove();
    $('activity-timeline').querySelector('.activity-timeline-coverage')?.remove();
    $('activity-timeline').timelineMarkup = '';
    searchEvent = null; actionEvents = null;
    clearOutcome();nestedDetails.clear();latest=null;evidence=null;undatedExpanded=false;$('workspace-strategy-summary')?.remove();close();dialog.replaceChildren();savedFocus=null;$('growth-publication-list')?.replaceChildren();$('growth-channels')?.replaceChildren();delete $('growth-channels').dataset.channelCards;historyFilters.status='EXECUTED';historyPeriod=null;historyFilters.days=null;historyFilters.platform='ALL';$('workspace-history-filters')?.remove();entry.hidden=true;document.body.classList.remove('workspace-v3');$('growth-period-control').hidden=true;text('growth-period-label','All-time results · Recorded payments');$('results-acquisition-summary')?.remove();clearResultsPlot();}
  window.PartizanWorkspaceV3={renderHome,renderResults,clear,compactStatus};
  function selectPeriod(days) {
    historyFilters.days = days;
    const filter = $('growth-period-select');
    filter.value = days;
    filter.dispatchEvent(new Event('change', {bubbles:true}));
  }
  function applyRoute(){
    if(!enabled())return;
    const [path,query]=location.hash.replace(/^#\//,'').split('?'), parts=(path||'overview').split('/');
    const requested=new URLSearchParams(query||'').get('period');
    if(['7','30'].includes(requested))period=requested;
    applyingRoute=true;
    if(['overview','review','results','activity','strategy','channels','project','settings'].includes(parts[0])){
      close();navigate(parts[0],{view:parts[1],scroll:false});
      if(parts[0]==='project'&&parts[1])document.querySelectorAll('.project-evidence-nav button').forEach(b=>{if(b.dataset.projectView===parts[1])b.click();});
    }
    if(parts[0]==='publication')publication(parts[1]);
    if(parts[0]==='channel')channel(parts[1]);
    if(parts[0]==='balance')balance();
    if(parts[0]==='measurement')measurement();
    if(parts[0]==='profile')profile();
    if($('results-period').value!==period){$('results-period').value=period;$('results-period').dispatchEvent(new Event('change'));}
    if(parts[0]==='results')revealPlotDay(resultsPlot.querySelector('button[aria-checked=true]'));
    if(current())renderHome(current());
    applyingRoute=false;
  }
  function revealLlmCosts() {
    // Results' owner-only costs section becomes visible via the performance
    // adapter after the route changes. Wait for route replay/layout before
    // focusing and scrolling the actual heading rather than the old panel.
    const requestedProject = project();
    navigate('results');setHash('results');
    const costs = $('results-llm-costs');
    costs.open = true;
    const frame = callback => typeof window.requestAnimationFrame === 'function'
      ? window.requestAnimationFrame(callback) : window.setTimeout(callback, 0);
    frame(() => frame(() => {
      if (project() !== requestedProject || !/^#\/results(?:\?|$)/.test(location.hash)
          || costs.hidden || costs.closest('.tab-panel.hidden,[data-design-hidden]')) return;
      costs.open = true;
      const heading = costs.querySelector('summary');
      heading.focus({preventScroll:true});
      heading.scrollIntoView?.({block:'center',inline:'nearest'});
    }));
  }
  document.addEventListener('click',event=>{
    const el=event.target.closest('button');if(!el||!enabled())return;
    if (el.matches('[data-report-period]')) {
      selectPeriod(el.dataset.reportPeriod);
      return;
    }
    if (el.matches('[data-overview-month]')) {
      const filter = $('growth-period-select');
      filter.value = '30';
      filter.dispatchEvent(new Event('change', {bubbles: true}));
      // The short-period action is replaced once the selected period changes.
      $('workspace-outcome-heading').focus({preventScroll:true});
      return;
    }
    if (el.dataset.ownerAction === 'telegram') {
      navigate('channels');
      window.dispatchEvent(new CustomEvent('partizan:manage-channel', {detail:{platform:'TELEGRAM'}}));
      setHash('channels');
      return;
    }
    if (el.dataset.ownerAction === 'limit') {
      window.dispatchEvent(new CustomEvent('partizan:open-spending-limit', {detail:{projectId:project()}}));
      return;
    }
    if (el.dataset.ownerAction === 'balance') { setHash('balance'); balance(); return; }
    if (el.dataset.ownerAction === 'product') {
      const draft = currentClarification();
      if (!draft) return;
      navigate('project');
      setHash('project/product');
      document.querySelector('.project-evidence-nav [data-project-view="product"]')?.click();
      $('project-details-card')?.showProductRescan?.(draft);
      $('product-rescan-name')?.focus();
      return;
    }
    if(el.matches('[data-v3-publications-trend]')){
      navigate('results');setHash('results');
      selectedResultsDay=null;
      $(selected().acquisition.kind==='WORK'?'results-chart-customers':'results-chart-publications').click();
      const heading=$('results-chart-title');
      heading.focus({preventScroll:true});heading.scrollIntoView?.({block:'center'});
      return;
    }
    if(el.matches('[data-outcome-tracking],[data-open-goal]')){
      navigate('results');setHash('results');
      const connection = $('results-connection');
      connection.open = true;
      connection.querySelector('summary').focus();
      return;
    }
    if(el.matches('[data-task-search-details]')){navigate('activity',{view:'progress'});setHash('activity/progress');return;}
    if(el.matches('[data-task-llm],#settings-llm')){revealLlmCosts();return;}
    if(el.matches('[data-v3-close]')){if(isDetailRoute(location.hash)){closeRoute();}else close();return;}
    if(el.matches('[data-v3-back]')){history.back();return;}
    if(el.matches('[data-v3-product]')){close();navigate('project');setHash('project/product');return;}
    if(el.matches('[data-v3-tests]')){navigate('strategy',{view:'tests'});setHash('strategy/tests');return;}
    if(el.matches('[data-v3-publication]')){setHash('publication/'+el.dataset.v3Publication);publication(el.dataset.v3Publication);return;}
    if(el.matches('[data-v3-channel]')){setHash('channel/'+el.dataset.v3Channel);channel(el.dataset.v3Channel);return;}
    if(el.matches('[data-v3-edit-limit]')) {
      window.dispatchEvent(new CustomEvent('partizan:open-spending-limit', {detail:{projectId:project()}})); return;
    }
    if(el.matches('[data-v3-balance],#growth-balance-details')){event.preventDefault();setHash('balance');balance();return;}
    if(el.matches('[data-v3-profile],#project-profile,[data-telegram-profiles]')){if(location.hash.startsWith('#/profile?'))profile();else setHash('profile');return;}
    if(el.matches('[data-v3-measurement]')){setHash('measurement');measurement();return;}
    if(el.matches('[data-v3-permission]')){
      close();
      navigate('settings');
      setHash('settings');
      window.dispatchEvent(new CustomEvent('partizan:reveal-control', {detail:{id:'guardrail-form'}}));
      $('max-cac').focus();
      return;
    }
    if(el.matches('[data-v3-fund],[data-v3-native-budget]')){close();navigate('settings');setHash('settings');$('design-budget').open=true;if(el.matches('[data-v3-fund]'))$('overview-fund-button').click();else $('design-budget').querySelector('summary').focus();return;}
    if(el.matches('[data-v3-manage]')){close();navigate('channels');window.dispatchEvent(new CustomEvent('partizan:manage-channel',{detail:{platform:el.dataset.v3Manage}}));setHash('channels');return;}
    if(el.matches('[data-v3-strategy]')){navigate('strategy');setHash('strategy');return;}
    if(el.id==='workspace-project-entry'){ $('project-menu').open=false;setHash('project/product'); }
    if(el.matches('.tab-button[data-tab="settings"]')&&!el.dataset.projectNavigation){ $('project-menu').open=false;setHash('settings'); }
    if(el.closest('.project-evidence-nav') && el.dataset.projectView)setHash('project/'+el.dataset.projectView);
    if(el.matches('.ws-nav [data-tab=overview]'))setHash('overview');
    if(el.matches('.ws-nav [data-tab=activity]')&&!el.dataset.workspaceInternalNavigation)setHash('results');
    if(el.dataset.designResult){const view=el.dataset.designResult;setHash(['history','progress'].includes(view)?'activity/'+view:view==='tests'?'strategy/tests':'strategy');}
    if(el.matches('.ws-nav [data-tab=channels]'))setHash('channels');
    if(el.dataset.workspaceSection)setHash(el.dataset.workspaceSection);
  });
  document.addEventListener('change',event=>{
    if(!enabled())return;
    if(event.target.id==='growth-period-select'||event.target.id==='results-period'){
      period=event.target.value;if($('results-period').value!==period){$('results-period').value=period;$('results-period').dispatchEvent(new Event('change'));}
      if(current())renderHome(current());
      const hash=location.hash.split('?')[0]||'#/overview';history.replaceState({},'',location.pathname+location.search+hash+'?period='+period);
    }
  });
  dialog.addEventListener('cancel',event=>{event.preventDefault();if(isDetailRoute(location.hash))closeRoute();else close();});
  window.addEventListener('hashchange',applyRoute);
  window.addEventListener('partizan:languagechange',()=>{
    if(current())renderHome(current());
    if (dialog.open && disposeProfiles) profile();
  });
  window.addEventListener('partizan:workspace-loading', event => {
    if (!current() || latest.projectId !== event.detail?.projectId) clear();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.accessLost && current() && latest.projectId === event.detail.projectId) clear();
  });
  $('project-switcher')?.addEventListener('change',clear,true);
  new MutationObserver(()=>{if($('workspace').classList.contains('hidden'))clear();}).observe($('workspace'),{attributes:true,attributeFilter:['class']});
  const receiveWorkspace =event=>{
    if(event.detail?.data&&event.detail.projectId===project()){
      renderHome(event.detail.data);applyRoute();
    }
  };
  window.addEventListener('partizan:workspace-ready', receiveWorkspace);
  window.addEventListener('partizan:workspace-snapshot', receiveWorkspace);
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
  window.dispatchEvent(new CustomEvent('partizan:launch-state-request', {detail:{projectId:project()}}));
})();
