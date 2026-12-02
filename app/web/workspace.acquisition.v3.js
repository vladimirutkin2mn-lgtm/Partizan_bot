/* Read-only v3 presentation. Mutations continue through the existing native controls. */
(() => {
  const $ = id => document.getElementById(id);
  if (!$('workspace')) return;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const money = value => typeof value === 'number' && value > 0 && value < .000001 ? '<$0.000001' : typeof value === 'number' && Number.isFinite(value)
    ? `$${value.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 6})}` : '—';
  const isDetailRoute = path => /^(publication|channel|balance|measurement|profile)(?:\/|\?|$)/.test(path.replace(/^#\//,''));
  const text = (id, value) => { if ($(id) && $(id).textContent !== String(value)) $(id).textContent = value; };
  const name = platform => ({TELEGRAM:'Telegram', INSTAGRAM:'Meta', REDDIT:'Reddit', TIKTOK:'TikTok', UNASSIGNED:'Unassigned'}[platform] || platform);
  const date = (value, {utc = false} = {}) => {
    const d = new Date(value);
    const timeZone = utc ? 'UTC' : 'Europe/Moscow';
    return value && Number.isFinite(d.getTime()) ? d.toLocaleString('en-GB', {dateStyle:'medium', timeStyle:'short', timeZone}) + (utc ? ' UTC' : ' MSK') : 'Date not recorded';
  };
  const resultDate = value => date(value, {utc: true});
  const day = value => value ? String(value).slice(0, 10) : 'Unknown date';
  const url = value => { try {const u = new URL(value); return ['http:','https:'].includes(u.protocol) ? u.href : '';} catch (_) {return '';} };
  const project = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  let latest = null, lastProject = null, period = '7', applyingRoute = false;
  let activePublication = null, savedFocus = null, internalNavigation = false, viewGeneration = 0;
  let detailOrigin = '#/overview', evidence = null, undatedExpanded = false;
  const current = () => latest?.projectId === project() ? latest.data : null;
  const selected = () => current()?.performance?.periods?.[period];
  const enabled = () => Boolean(selected()?.acquisition);
  const costLabel = a => a.kind === 'VISIT' ? 'Cost per recorded visit' : 'Cost per attributed result';
  const measurementText = a => `${a.definition} ${a.coverage_note}`;
  const navigate = (section, extra = {}) => window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section, ...extra}}));
  const setHash = path => {
    if (!enabled() || applyingRoute) return;
    const next = `#/${path}?period=${period}`;
    if (location.hash !== next) {
      if (isDetailRoute(path) && !dialog.open)
        detailOrigin = isDetailRoute(location.hash) ? '#/overview' : location.hash || '#/overview';
      internalNavigation = true; location.hash = next;
    }
  };

  const dialog = document.createElement('dialog'); dialog.id = 'workspace-evidence-dialog';
  dialog.className = 'workspace-evidence-dialog'; dialog.setAttribute('aria-labelledby', 'workspace-evidence-title');
  document.body.append(dialog);
  const close = () => {viewGeneration++;if (dialog.open) dialog.close(); activePublication = null; savedFocus?.focus?.({preventScroll:true});};
  const closeRoute = () => {
    close(); const origin = detailOrigin.split('?')[0] + '?period=' + period;
    history.replaceState({},'',location.pathname+location.search+origin); applyRoute();
  };
  const show = (title, body) => {
    viewGeneration++;
    if (!dialog.open) savedFocus = document.activeElement;
    dialog.innerHTML = `<header><div>${dialog.open && internalNavigation ? '<button class="text-button" data-v3-back type="button">← Back</button>' : ''}<h2 id="workspace-evidence-title">${esc(title)}</h2></div><button type="button" data-v3-close aria-label="Close details">×</button></header><div class="workspace-evidence-body">${body}</div>`;
    if (!dialog.open) dialog.showModal();
  };
  const definition = (label, value) => `<div><dt>${esc(label)}</dt><dd>${esc(value || 'Not recorded')}</dd></div>`;
  const publication = id => {
    const p = selected()?.publications?.find(row => row.action_id === id);
    if (!p) {show('Record unavailable', '<p>This publication is not in the retained results for this period. Open Activity for the saved action history.</p>'); return;}
    activePublication = id;
    const basis = p.preparation_basis, target = url(p.target_url), a = selected().acquisition;
    show(p.title, `<p class="v3-meta">${esc(name(p.platform))} · Confirmed publication · ${esc(resultDate(p.published_at))}</p>
      <section class="v3-published-content"><h3>Published content</h3><blockquote>${esc(p.content_text || 'No saved text')}</blockquote>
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
    const finite = v => typeof v === 'number' && Number.isFinite(v);
    const reconcile = [b.funded_usd,b.used_usd,b.reserved_usd ?? 0,b.available_usd].every(finite)
      && Math.abs(b.funded_usd - b.used_usd - (b.reserved_usd || 0) - b.available_usd) < .000001;
    show('Growth balance', `<div class="v3-metrics">${metric('Available',money(b.available_usd))}${metric('Reserved · not spent',money(b.reserved_usd ?? 0))}${metric('Spent · all time',money(b.used_usd))}</div>
      <p>${reconcile ? `${money(b.funded_usd)} added = ${money(b.used_usd)} spent + ${money(b.reserved_usd ?? 0)} reserved + ${money(b.available_usd)} available.` : 'The canonical available, reserved and spent amounts are shown separately. A reconciliation is not established.'}</p>
      <p>Channel choices determine where new work is allowed. Adding funds does not change those choices. A reservation is not a settled charge.</p>
      <button class="button button-primary" type="button" data-v3-fund>Add funds</button><h3>Recorded transactions</h3>
      ${performance?.spending_history_reconciled ? '<p class="v3-meta">Dated costs reconcile to all-time spend. Provider costs include their proportional management fee allocation.</p>' : '<p class="v3-unknown">The available dated records do not fully reconcile to total spend. Missing transactions or dates are not invented; the canonical total remains above.</p>'}
      ${(performance?.spending_records || []).map(r => `<div class="v3-transaction"><div><strong>${esc(r.description)}</strong><small>${esc(date(r.occurred_at))}${r.platform?' · '+esc(name(r.platform)):''}</small></div><span>${r.kind === 'TOPUP'?'+':'−'}${esc(money(r.amount_usd))}</span></div>`).join('') || '<p>No matching transaction records are available.</p>'}
      ${performance?.spending_history_truncated ? '<p>Showing the 200 most recent available records.</p>' : ''}
      <details><summary>More budget and payment controls</summary><button class="text-button" data-v3-native-budget>Open budget settings →</button></details>`);
  };

  const profile = async () => {
    const requested=project();if(!current())return;
    show('Profile & stories','<p>Reading saved profile assets…</p>');const generation=viewGeneration;
    const read=async path=>{const r=await fetch(path,{credentials:'same-origin'});if(!r.ok)throw new Error('Saved assets could not be read.');return r.json();};
    try{
      const path=`/customer/workspace/${encodeURIComponent(requested)}/telegram/profile-packs`;
      const raw=await read(path);if(project()!==requested||!current()||generation!==viewGeneration||!dialog.open)return;if(!Array.isArray(raw))throw new Error('Invalid saved-assets response');const packs=raw.filter(p=>String(p.project_id)===String(requested));
      const stories=await Promise.allSettled(packs.map(p=>read(path+'/'+encodeURIComponent(p.id)+'/story-publications')));
      if(project()!==requested||!current()||generation!==viewGeneration||!dialog.open)return;
      show('Profile & stories', `<p>Retained profile versions and up to 100 stories per profile. Saved applied/published states are shown as recorded; the current remote profile and story availability are not rechecked here.</p>`+
        (packs.length?packs.map((p,i)=>{
          const row=stories[i], items=row.status==='fulfilled'&&Array.isArray(row.value)?row.value.filter(x=>String(x.project_id)===String(requested)&&String(x.pack_id)===String(p.id)):null;
          const avatar=p.avatar?`<img class="v3-avatar" src="${path}/${encodeURIComponent(p.id)}/avatar" alt="Saved profile avatar">`:'';
          return `<section class="v3-profile-asset">${avatar}<h3>${esc(p.display_name||p.name||'Saved profile')}</h3><p class="v3-meta">${esc(p.status)} · ${esc(date(p.applied_at||p.updated_at||p.created_at))}</p><blockquote>${esc(p.bio||'No bio recorded')}</blockquote><p>Product entry: ${esc(p.cta_value||'Not recorded')}</p><h4>Stories</h4>${items===null?'<p>Saved stories could not be read. This is not evidence of an empty history.</p>':items.length?items.map(story=>`<div class="v3-story-asset"><strong>${esc(story.status)}</strong><p>${esc(story.caption||'No caption recorded')}</p>${story.image?`<img loading="lazy" class="v3-story-image" src="/customer/workspace/${encodeURIComponent(requested)}/telegram/story-publications/${encodeURIComponent(story.id)}/image" alt="Saved story visual">`:''}<small>${esc(date(story.published_at||story.created_at))}</small>${story.last_observed_at?`<p>Last observed: ${esc(date(story.last_observed_at))}</p>`:''}</div>`).join(''):'<p>No retained story publication for this profile.</p>'}</section>`;
        }).join(''):'<p>No saved profile pack is available. The connected account is shown in channel settings; a missing preview is not evidence that its remote profile is empty. Return to Telegram settings to inspect the connected account. Automatic asset generation and installation are not available from this read-only view.</p>'));
      dialog.querySelectorAll('img').forEach(image=>image.addEventListener('error',()=>{image.hidden=true;}));
    }catch(_){if(project()===requested&&generation===viewGeneration&&dialog.open)show('Profile & stories','<p>Saved assets could not be read. Reopen this view to retry; no missing or empty profile is inferred.</p>');}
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
    summary.innerHTML = `<h2>The approach & its evidence</h2>
      <p class="v3-meta">${reviewed ? 'Saved product understanding' : pending ? 'Proposed understanding · waiting for your review' : 'Product understanding needs review'}${saved?.product_revision_id ? ' · revision '+esc(saved.product_revision_id.slice(0,12)) : ''}</p>
      ${!reviewed || saved?.dependent_research_status === 'REFRESH_REQUIRED' ? '<p class="v3-unknown">Review the product basis before treating the audience or approach below as current. Historical actions keep their own saved basis.</p>' : ''}
      ${detail('Product & value',`<p>${esc(legacy && !pending ? current()?.project?.brief || 'The saved legacy description needs review.' : facts.description || 'No product description is available yet.')}</p>`)}
      ${detail('Who we are looking for',hypotheses.length ? '<ul>'+hypotheses.map(h=>`<li>${esc(h)}</li>`).join('')+'</ul><p class="v3-meta">Product-derived hypotheses; customer response has not validated these segments.</p>' : '<p>No specific audience hypothesis is saved. Review the product details to establish the basis for future research.</p>')}
      ${detail('Approach recorded for the latest available publication',basis ? `<p>${esc(basis.approach?.hypothesis || 'No hypothesis recorded')}</p><p class="v3-meta">Historical preparation · ${esc(date(basis.prepared_at))}. This is not proof of today’s active strategy.</p>` : '<p>No preparation approach was retained for these historical publications. A new strategy or learning is not inferred from their existence.</p>')}
      ${detail('Character & tone',voice ? `<p>${esc(voice.character?.character_summary)}</p><p>${esc(voice.character?.default_tone)}</p>` : '<p>No current assigned writing style is recorded. Saved candidates and previous versions can be inspected in the product settings.</p>')}
      ${detail('Recorded learning decisions',decisions.length ? decisions.slice(0,5).map(d=>`<p><strong>${esc(d.decision || d.outcome || 'Saved decision')}</strong> · ${esc((d.reasons || []).join('; '))}</p>`).join('') : '<p>No retained learning decision explains a change of approach yet. Operational checks are shown in Activity.</p>')}
      ${detail('Still unknown',`<p>${esc(selected().acquisition.kind === 'WORK' ? 'Customer response is not measured. Publications do not establish visits, bot starts or customers.' : 'Recorded attribution does not prove incremental impact or identify which audience hypothesis works best.')}</p>`)}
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
    evidence=event.detail;renderStrategy();
  });
  window.addEventListener('partizan:communities-rendered',renderStrategy);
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
    homePeriod(); text('growth-period-label', `${p.start}–${p.end} · UTC`);
    const primary = $('growth-customers'), secondary = $('growth-cac');
    primary.previousElementSibling.textContent = a.label;
    text('growth-customers', a.count); text('growth-customers-note', a.kind === 'WORK' ? 'Confirmed work, not acquired customers' : 'Recorded attributed events');
    $('growth-spend').previousElementSibling.textContent='Spent in this period'; text('growth-spend',money(p.spent_usd));
    secondary.previousElementSibling.textContent = a.kind === 'WORK' ? 'Communities with publications' : costLabel(a);
    text('growth-cac',a.kind === 'WORK' ? a.community_count ?? '—' : money(a.cost_per_result_usd));
    text('growth-cac-note',a.kind === 'WORK' ? 'Only identifiable community destinations' : 'Period spend ÷ recorded results');
    text('growth-tracking-note',measurementText(a));
    text('growth-balance-note',b.reserved_usd > 0 ? `${money(b.reserved_usd)} reserved; not yet spent.` : 'Unused funds remain available.');
    text('growth-trend-title',a.label);
    let measured = $('growth-measurement-summary');
    if (!measured) {
      measured = document.createElement('div'); measured.id = 'growth-measurement-summary';
      measured.innerHTML = '<span>Customers acquired</span><strong>—</strong><small>Customers and CAC not measured</small>';
      document.querySelector('.growth-summary').append(measured);
    }
    const lacksCustomerResults = a.kind === 'WORK';
    measured.querySelector('span').textContent = lacksCustomerResults ? 'Customers acquired' : 'Confirmed publications';
    measured.querySelector('strong').textContent = lacksCustomerResults ? '—' : String(p.publication_count ?? '—');
    measured.querySelector('small').textContent = lacksCustomerResults ? 'Customers and CAC not measured' : 'Delivered';
    const bars = a.daily || [], peak=Math.max(1,...bars.map(x=>x.count));
    $('growth-daily').dataset.days=String(bars.length);
    const trendPeriod=document.querySelector('.growth-trend .growth-section-head > span');if(trendPeriod)trendPeriod.textContent=`Last ${period} days · UTC`;
    const pauseCopy=document.querySelector('.workspace-global-pause > span');if(pauseCopy)pauseCopy.textContent='New automatic work is paused. Check Activity for any unfinished external work.';
    $('growth-daily').innerHTML = `<div class="growth-bars" role="img" aria-label="${esc(a.label+' by day, UTC. '+bars.map(x=>x.day+': '+x.count).join('; '))}">${bars.map((x,i)=>`<div class="growth-bar-column"><div class="growth-bar-space"><span>${x.count}</span><div class="growth-bar" style="height:${90*x.count/peak}px"></div></div><small>${bars.length<=7||[0,10,20,bars.length-1].includes(i)?esc(day(x.day).slice(5)):''}</small></div>`).join('')}</div><button class="text-button" data-v3-measurement>What is measured →</button>`;
    const published = p.publications || [];
    text('design-recent-title',published[0]?.title || 'No confirmed publications in this period');
    text('design-recent-copy',published[0] ? date(published[0].published_at) : 'A draft or queued task is not a completed publication.');
    $('growth-publication-details').hidden = !published.length;
    $('growth-publication-list').innerHTML = published.slice(0,3).map(row=>`<button class="v3-record" data-v3-publication="${esc(row.action_id)}"><strong>${esc(row.title)}</strong><span>${esc(date(row.published_at))} →</span></button>`).join('');
    const markers = {TELEGRAM:'↗', INSTAGRAM:'∞', REDDIT:'r', TIKTOK:'♪'};
    const channelCards = (data.overview_channels ?? data.channels ?? []).map(c => {
      const mode = c.mode === 'OFF' ? 'Off' : data.autopilot?.autopilot_status === 'PAUSED' ? 'Project paused'
        : c.mode === 'RESEARCH_ONLY' ? 'Research only' : c.platform === 'TELEGRAM' && data.project?.telegram_review_policy === 'REQUIRE_APPROVAL'
          ? 'Manual approval' : 'Enabled';
      return `<button class="growth-channel task-channel" type="button" aria-label="Manage ${esc(name(c.platform))}" data-v3-manage="${esc(c.platform)}"><span class="task-channel-icon" aria-hidden="true">${esc(markers[c.platform] || '•')}</span><span><strong>${esc(name(c.platform))}</strong><small>${mode}</small></span><i aria-hidden="true">›</i></button>`;
    }).join('');
    const channelHtml = data.channels_state === 'UNAVAILABLE'
      ? '<p role="alert">Channel controls are unavailable. Your results remain available. <button class="text-button" data-retry-channel-controls>Retry channel controls</button></p>'
      : channelCards || (data.channels_state === 'LOADING'
        ? '<p role="status">Reading channel controls…</p>' : '<p>No channel controls are available.</p>');
    const channelGrid = $('growth-channels');
    if (channelGrid.dataset.channelCards !== channelHtml) {
      channelGrid.innerHTML = channelHtml; channelGrid.dataset.channelCards = channelHtml;
    }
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
  const resultsDayFormat = new Intl.DateTimeFormat('en-GB', {day:'numeric', month:'short', timeZone:'UTC'});
  const resultsMeasures = {
    WORK: {title:'Publications over time', unit:'publication'},
    PAID: {title:'Attributed paying customers over time', unit:'paying customer'},
    SIGNUP: {title:'Attributed signups over time', unit:'signup'},
    BOT_START: {title:'Attributed bot starts over time', unit:'bot start'},
    VISIT: {title:'Recorded visits over time', unit:'visit event'},
  };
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
    plotDays().forEach(choice => {
      choice.tabIndex = choice === button ? 0 : -1;
      choice.setAttribute('aria-checked', String(choice === button));
    });
    text('results-day-readout', button.getAttribute('aria-label'));
    if (focus) button.focus({preventScroll:true});
    if (reveal) revealPlotDay(button);
  };
  resultsPlot.addEventListener('click', event => {
    const button = event.target.closest('button[data-results-day]');
    if (button) selectPlotDay(button);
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
      if (!/^\d{4}-\d{2}-\d{2}$/.test(row?.day)) return [];
      const date = new Date(`${row.day}T00:00:00Z`);
      if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== row.day) return [];
      return [{day:row.day, date, count:Number.isFinite(row.count) ? row.count : null}];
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
    resultsPlot.setAttribute('aria-label',`${label} by day, UTC`);
    resultsPlot.setAttribute('aria-describedby','results-day-hint');
    const max = Math.max(.000001, ...values.map(row => row.count || 0));
    resultsPlot.innerHTML = values.map(row => {
      const {day, date, count} = row;
      const dateLabel = resultsDayFormat.format(date);
      const value = count === null ? 'No data' : measure
        ? `${count} ${measure.unit}${count === 1 ? '' : 's'}`
        : money(count);
      const visibleValue = dense ? '' : `<b>${esc(measure ? count ?? '—' : value)}</b>`;
      const bar = count === null ? '' : `<i style="height:${Math.max(0, count / max * 120)}px"></i>`;
      return `<button type="button" class="results-chart-day" role="radio" data-results-day="${esc(day)}" aria-label="${esc(`${dateLabel} · ${value}`)}" aria-checked="false" tabindex="-1"><span class="results-day-plot" aria-hidden="true">${visibleValue}${bar}</span><span class="results-chart-tick" aria-hidden="true">${esc(day.slice(5))}</span></button>`;
    }).join('');
    resultsPlot.scrollLeft = oldScroll;
    const choices = plotDays();
    const selected = choices.find(button => button.dataset.resultsDay === selectedResultsDay);
    selectPlotDay(selected || choices.at(-1), {focus:restoreFocus});
  };

  function renderResults(payload, metricName, visible) {
    const p=payload?.periods?.[$('results-period').value], a=p?.acquisition;
    if (!a) { clearResultsPlot(); return false; }
    period=$('results-period').value;
    if(current())renderHome(current());
    const spent=p.spend_state==='OBSERVED', count=a.count, primary=metricName==='customers';
    const measure=resultsMeasures[a.kind] || {title:`${a.label} over time`, unit:'result'};
    $('results-period').disabled=false;
    text('results-period-dates',`${p.start}–${p.end} · UTC`);
    text('results-chart-title',primary?measure.title:'Spend over time');
    text('results-chart-customers',a.kind==='WORK'?'Publications':a.label);
    $('results-chart-customers').setAttribute('aria-pressed',String(primary));
    $('results-chart-spend').setAttribute('aria-pressed',String(!primary));
    text('results-chart-total',primary?`${count} ${a.kind==='WORK'?'confirmed publications':a.label.toLowerCase()}`:money(p.spent_usd));
    text('results-chart-companion',primary?`${money(p.spent_usd)} spent in this period`:`${count} ${a.label.toLowerCase()}`);
    let totals=$('results-acquisition-summary');
    if(!totals){totals=document.createElement('div');totals.id='results-acquisition-summary';totals.className='v3-metrics';$('results-performance').querySelector('.results-performance-head').after(totals);}
    totals.innerHTML=metric(a.label,count)+metric('Spent',money(p.spent_usd))+metric(a.kind==='WORK'?'Communities with publications':costLabel(a),a.kind==='WORK'?a.community_count??'—':money(a.cost_per_result_usd));
    if (p.meta_bot) {
      totals.insertAdjacentHTML('beforeend',
        metric('Meta link visits', p.meta_bot.link_visits, 'Recorded by Partizan campaign links.')
        + metric('Bot starts from Meta', p.meta_bot.confirmed_bot_starts ?? 'Not connected', 'Confirmed by the Telegram bot.'));
    }
    const values=primary?(a.daily||[]):(spent?(p.daily||[]).map(row=>({day:row.day,count:row.spent_usd})):[]);
    const emptyMessage=spent||primary?'No daily results were recorded in this period.'
      :'Daily costs are unavailable because the dated records do not reconcile to the canonical total.';
    renderResultsPlot(values,primary?measure:null,primary?a.label:'Spend, USD',emptyMessage);
    text('results-chart-note',primary?measurementText(a):'Dated used funds, including management fees allocated to provider costs.');
    const headers=$('results-channel-rows').closest('table').querySelectorAll('thead th');headers[2].textContent=a.label;headers[3].textContent=a.kind==='WORK'?'Acquisition cost':'Cost per result';
    $('results-channel-rows').innerHTML=p.channels.map(c=>{
      const measured=a.kind==='WORK'||a.measured_platforms.includes(c.platform), n=measured?a.channel_counts[c.platform]||0:null;
      const cost=a.kind!=='WORK'&&n>0&&c.spent_usd!=null?c.spent_usd/n:null;
      return `<tr><th scope="row"><button class="text-button" data-v3-channel="${esc(c.platform)}">${esc(name(c.platform))} →</button></th><td>${esc(money(c.spent_usd))}</td><td>${n??'Not measured'}</td><td>${a.kind==='WORK'?'Not measured':esc(money(cost))}</td></tr>`;
    }).join('')+(p.unassigned_spend_usd>0?`<tr><th scope="row">Unassigned spend</th><td>${esc(money(p.unassigned_spend_usd))}</td><td>Not assigned</td><td>—</td></tr>`:'');
    text('results-spend-note',spent?'Period costs include fees. Acquisition costs are withheld where measurement and spending coverage differ.':`Dated period costs are unavailable. Canonical all-time spend: ${money(payload.all_time_spent_usd)}.`);
    const pubTable=$('results-publication-rows').closest('.results-performance-section');pubTable.querySelector('h2').textContent='Confirmed publications';pubTable.querySelector('p').textContent='Open an item for its content, original context and historical preparation basis. Times are shown in UTC.';
    $('results-publication-rows').innerHTML=p.publications.slice(0,visible).map(row=>`<tr><td><strong>${esc(row.title)}</strong><small>${esc(name(row.platform))}</small></td><td>${esc(resultDate(row.published_at))}</td><td>${a.kind==='PAID'&&row.customers!=null?row.customers:'Not measured'}</td><td><button class="text-button" data-v3-publication="${esc(row.action_id)}">Details →</button></td></tr>`).join('');
    $('results-publications-empty').hidden=p.publications.length>0;
    text('results-publications-empty','No confirmed publications in this period. Drafts and attempts are not counted.');
    text('results-publication-coverage',`${Math.min(visible,p.publications.length)} of ${p.publication_count} confirmed publications · Publication date and acquisition-event date are separate.`);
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

  const historyFilters={status:'ALL',days:'ALL',platform:'ALL'};
  const filterHistory=()=>{
    if(!enabled())return;
    let controls=$('workspace-history-filters');
    const inbox=$('community-action-inbox');if(!inbox)return;
    if(!controls){
      controls=document.createElement('div');controls.id='workspace-history-filters';controls.className='v3-history-filters';controls.dataset.designGroup='history';
      controls.innerHTML='<label>Status<select data-history-filter="status"><option value="ALL">All states</option><option value="EXECUTED">Confirmed published</option><option value="PREPARED">Prepared</option><option value="APPROVED">Approved</option><option value="FAILED">Failed</option><option value="SKIPPED">Skipped</option></select></label><label>Period<select data-history-filter="days"><option value="ALL">All retained history</option><option value="7">Last 7 days</option><option value="30">Last 30 days</option><option value="UNKNOWN">Date not recorded</option></select></label><label>Channel<select data-history-filter="platform"><option value="ALL">All channels</option><option value="TELEGRAM">Telegram</option><option value="REDDIT">Reddit</option><option value="INSTAGRAM">Meta</option><option value="TIKTOK">TikTok</option></select></label><span id="workspace-history-coverage" role="status"></span>';
      inbox.before(controls);
    }
    controls.querySelectorAll('[data-history-filter]').forEach(n=>n.value=historyFilters[n.dataset.historyFilter]);
    const cards=[...inbox.querySelectorAll('.community-action-card')], asOf=new Date(current()?.performance?.as_of).getTime();let shown=0;
    for(const card of cards){
      const stamp=card.dataset.actionStatus==='EXECUTED'?card.dataset.executedAt:card.dataset.preparedAt, time=stamp?new Date(stamp).getTime():NaN;
      const known=Number.isFinite(time), cutoff=asOf-(Number(historyFilters.days)-1)*86400000;
      const visible=(historyFilters.status==='ALL'||card.dataset.actionStatus===historyFilters.status)
        &&(historyFilters.platform==='ALL'||card.dataset.platform===historyFilters.platform)
        &&(historyFilters.days==='ALL'||(historyFilters.days==='UNKNOWN'?!known:known&&time>=new Date(cutoff).setUTCHours(0,0,0,0)&&time<=asOf));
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
    text('workspace-history-coverage',`${shown} of ${cards.length} retained actions · unknown dates are not invented`);
  };
  document.addEventListener('change',e=>{if(e.target.dataset.historyFilter){historyFilters[e.target.dataset.historyFilter]=e.target.value;filterHistory();}});
  window.addEventListener('partizan:community-actions-rendered',filterHistory);

  const entry=document.createElement('button');entry.type='button';entry.id='workspace-balance-entry';entry.className='ws-section-button';entry.hidden=true;entry.dataset.v3Balance='';document.querySelector('.ws-account').append(entry);
  entry.addEventListener('click', () => {
    if (!enabled()) $('growth-balance-details').click();
  });
  function clear(){latest=null;evidence=null;undatedExpanded=false;$('workspace-strategy-summary')?.remove();close();dialog.replaceChildren();savedFocus=null;$('growth-publication-list')?.replaceChildren();$('growth-channels')?.replaceChildren();delete $('growth-channels').dataset.channelCards;historyFilters.status='ALL';historyFilters.days='ALL';historyFilters.platform='ALL';$('workspace-history-filters')?.remove();entry.hidden=true;document.body.classList.remove('workspace-v3');$('growth-period-control').hidden=true;text('growth-period-label','All-time results · Recorded payments');$('results-acquisition-summary')?.remove();clearResultsPlot();}
  window.PartizanWorkspaceV3={renderHome,renderResults,clear,compactStatus};
  function applyRoute(){
    if(!enabled())return;
    const [path,query]=location.hash.replace(/^#\//,'').split('?'), parts=(path||'overview').split('/');
    const requested=new URLSearchParams(query||'').get('period');
    if(['7','30'].includes(requested))period=requested;
    applyingRoute=true;
    if(['overview','review','results','activity','strategy','channels','project','settings'].includes(parts[0])){
      close();navigate(parts[0],{view:parts[1]});
      if(parts[0]==='project'&&parts[1])document.querySelectorAll('.project-evidence-nav button').forEach(b=>{if(b.textContent.toLowerCase()===parts[1])b.click();});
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
  document.addEventListener('click',event=>{
    const el=event.target.closest('button');if(!el||!enabled())return;
    if(el.matches('[data-task-search-details]')){navigate('activity',{view:'progress'});setHash('activity/progress');return;}
    if(el.matches('[data-task-llm]')){const costs=$('results-llm-costs');costs.open=true;costs.querySelector('summary').focus();return;}
    if(el.matches('[data-v3-close]')){if(isDetailRoute(location.hash)){closeRoute();}else close();return;}
    if(el.matches('[data-v3-back]')){history.back();return;}
    if(el.matches('[data-v3-product]')){close();navigate('project');setHash('project/product');return;}
    if(el.matches('[data-v3-tests]')){navigate('strategy',{view:'tests'});setHash('strategy/tests');return;}
    if(el.matches('[data-v3-publication]')){setHash('publication/'+el.dataset.v3Publication);publication(el.dataset.v3Publication);return;}
    if(el.matches('[data-v3-channel]')){setHash('channel/'+el.dataset.v3Channel);channel(el.dataset.v3Channel);return;}
    if(el.matches('[data-v3-balance],#growth-balance-details')){event.preventDefault();setHash('balance');balance();return;}
    if(el.matches('[data-v3-profile]')){if(location.hash.startsWith('#/profile?'))profile();else setHash('profile');return;}
    if(el.matches('[data-v3-measurement]')){setHash('measurement');measurement();return;}
    if(el.matches('[data-v3-fund],[data-v3-native-budget]')){close();navigate('settings');setHash('settings');$('design-budget').open=true;if(el.matches('[data-v3-fund]'))$('overview-fund-button').click();else $('design-budget').querySelector('summary').focus();return;}
    if(el.matches('[data-v3-manage]')){close();navigate('channels');window.dispatchEvent(new CustomEvent('partizan:manage-channel',{detail:{platform:el.dataset.v3Manage}}));setHash('channels');return;}
    if(el.matches('[data-v3-strategy]')){navigate('strategy');setHash('strategy');return;}
    if(el.id==='workspace-project-entry'){ $('project-menu').open=false;setHash('project/product'); }
    if(el.matches('.tab-button[data-tab="settings"]')&&!el.dataset.projectNavigation){ $('project-menu').open=false;setHash('settings'); }
    if(el.closest('.project-evidence-nav'))setHash('project/'+el.textContent.toLowerCase());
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
})();
