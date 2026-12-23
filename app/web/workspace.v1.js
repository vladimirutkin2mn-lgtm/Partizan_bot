(() => {
  const $ = (id) => document.getElementById(id);
  const params = new URLSearchParams(window.location.search);
  let account = null;
  let projectId = params.get('project');
  let workspace = null;
  let workspaceSnapshotReady = false;
  window.addEventListener('partizan:workspace-snapshot-request', () => {
    if (workspaceSnapshotReady && account && workspace?.project?.project_id === projectId)
      window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot',{detail:{projectId,data:workspace}}));
  });
  let metaOptions = null;
  let lastResearchResult = null;
  let researchGeneration = 0;
  let activeTab = 'overview';
  let activationAction = null;
  let activationOpportunityUrl = null;
  let researchAction = 'full';

  const WORKSPACE_BOOT_TIMEOUT_MS = 15000;
  const CHANNEL_BOOT_TIMEOUT_MS = 10000;
  let workspaceLoadGeneration = 0, channelLoadGeneration = 0;

  const api = async (path, options = {}) => {
    const { timeoutMs = 0, ...requestOptions } = options;
    const headers = new Headers(requestOptions.headers || {});
    if (requestOptions.body != null) headers.set('Content-Type', 'application/json');
    const controller = !requestOptions.signal && timeoutMs > 0 ? new AbortController() : null;
    const timeout = controller
      ? window.setTimeout(() => controller.abort(), timeoutMs)
      : null;
    let response, payload = {};
    try {
      response = await fetch(path, {
        ...requestOptions,
        headers,
        credentials: 'same-origin',
        signal: controller ? controller.signal : requestOptions.signal,
      });
      try {payload = await response.json();} catch (error) {
        if (error?.name === 'AbortError') throw error;
      }
    } catch (error) {
      if (error && error.name === 'AbortError') {
        const timeoutError = new Error('Partizan took too long to load this workspace. Please try again.');
        timeoutError.status = 408;
        throw timeoutError;
      }
      throw error;
    } finally {
      if (timeout != null) window.clearTimeout(timeout);
    }
    if (!response.ok) {
      const error = new Error(payload.detail || `Request failed (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return payload;
  };

  const showNotice = (message, error = false) => {
    const node = $('notice');
    node.toggleAttribute('data-service-copy', error);
    node.textContent = message;
    node.classList.toggle('error', error);
    node.classList.remove('hidden');
    window.setTimeout(() => node.classList.add('hidden'), 5200);
  };

  const escapeHtml = (value) => String(value == null ? '' : value).replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
  })[char]);
  const money = (value) => {
    const amount = Number(value || 0);
    const subcent = amount > 0 && amount < 0.01;
    return `${amount.toLocaleString(undefined, {
      minimumFractionDigits: subcent ? 3 : 0,
      maximumFractionDigits: subcent ? 3 : 2,
    })}`;
  };
  const roas = (value) => value == null ? '—' : `${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })}×`;

  const setActiveTab = (name) => {
    activeTab = name;
    document.querySelectorAll('.tab-button').forEach((button) => {
      button.classList.toggle('active', button.dataset.tab === name);
    });
    document.querySelectorAll('[data-tab-panel]').forEach((panel) => {
      panel.classList.toggle('hidden', panel.dataset.tabPanel !== name);
    });
  };

  document.querySelectorAll('.tab-button').forEach((button) => {
    button.addEventListener('click', () => setActiveTab(button.dataset.tab));
  });
  document.querySelectorAll('[data-open-tab]').forEach((button) => {
    button.addEventListener('click', () => setActiveTab(button.dataset.openTab));
  });

  const openFundingControls = () => {
    setActiveTab('settings');
    window.dispatchEvent(new CustomEvent('partizan:reveal-control', { detail: { id: 'fund-form' } }));
    const form = $('fund-form');
    if (form) form.scrollIntoView({ behavior: 'smooth', block: 'center' });
    const amount = $('fund-amount');
    if (amount) {
      window.setTimeout(() => {
        amount.focus();
        amount.select();
      }, 180);
    }
  };


  const revealResearch = () => {
    const tab = document.querySelector('#design-results-nav [data-design-result="research"]');
    if (tab) tab.click();
    else setActiveTab('activity');
    window.dispatchEvent(new CustomEvent('partizan:reveal-control', { detail: { selector: '.research-card' } }));
    const card = document.querySelector('.research-card');
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  const openResearchControls = () => {
    revealResearch();
    const button = $('research-button');
    if (button && !button.classList.contains('hidden') && !button.disabled) button.click();
  };

  const setActivationStep = (id, complete, current, stateText) => {
    const node = $(id);
    if (!node) return;
    node.classList.toggle('complete', complete);
    node.classList.toggle('current', current);
    const state = node.querySelector('.activation-step-state');
    if (state) state.textContent = stateText;
  };

  const renderActivationPreview = (directions, opportunity, researchStatus = 'NOT_RUN', researchMessage = '') => {
    const preview = $('activation-preview');
    const opportunityContainer = $('activation-preview-opportunity');
    const directionsContainer = $('activation-preview-directions');
    activationOpportunityUrl = null;

    if (opportunity) {
      const maxCost = Number(opportunity.estimated_cost_max_usd || 0);
      const minCost = Number(opportunity.estimated_cost_min_usd || 0);
      const cost = maxCost === 0
        ? '$0'
        : (minCost === maxCost ? money(maxCost) : `${money(minCost)}–${money(maxCost)}`);
      const evidence = Array.isArray(opportunity.provenance) ? opportunity.provenance[0] : null;
      activationOpportunityUrl = opportunity.url || (evidence && evidence.url) || null;
      $('activation-preview-label').textContent = 'Real public-web research · not a conversion claim';
      opportunityContainer.innerHTML = `
        <article>
          <span>${escapeHtml(opportunity.surface.replaceAll('_', ' ').toLowerCase())}</span>
          <strong>${escapeHtml(opportunity.title)}</strong>
          <p>${escapeHtml(opportunity.rationale)}</p>
          <div><b>Recommended move</b><small>${escapeHtml(opportunity.recommended_action)}</small></div>
          <div><b>Estimated cash cost</b><small>${escapeHtml(cost)}</small></div>
          <div><b>Signal to watch</b><small>${escapeHtml(opportunity.signal_to_watch)}</small></div>
          ${evidence ? `<a href="${escapeHtml(evidence.url)}" target="_blank" rel="noopener noreferrer">Evidence · ${escapeHtml(evidence.title || 'public source')} ↗</a>` : ''}
        </article>`;
      directionsContainer.innerHTML = '';
      opportunityContainer.classList.remove('hidden');
      preview.classList.remove('hidden');
      return;
    }

    const items = Array.isArray(directions) ? directions.slice(0, 3) : [];
    const researchPending = researchStatus === 'NEEDS_MORE_RESEARCH' || researchStatus === 'UNAVAILABLE';
    $('activation-preview-label').textContent = researchPending
      ? (researchStatus === 'UNAVAILABLE'
        ? 'Public-web research unavailable · no synthetic fallback'
        : 'Evidence threshold not met · hypotheses only')
      : 'Starting hypotheses · not public-web proof yet';
    opportunityContainer.innerHTML = '';
    opportunityContainer.classList.add('hidden');
    preview.classList.toggle('hidden', items.length === 0);
    directionsContainer.innerHTML = items.map((item) => `
      <article>
        <span>Hypothesis · ${escapeHtml(item.potential === 'HIGH' ? 'strong starting direction' : 'worth investigating')}</span>
        <strong>${escapeHtml(item.name)}</strong>
        <p>${escapeHtml(item.rationale)}</p>
      </article>
    `).join('') + (researchPending && researchMessage
      ? `<article class="research-state-card"><span>Research status</span><strong>Partizan will not invent an opportunity.</strong><p>${escapeHtml(researchMessage)}</p></article>`
      : '');
  };

  const renderActivation = (project, overview, data) => {
    const funded = overview.growth_balance.funded_usd > 0;
    const researchReady = project.research_state === 'READY';
    const needsInput = project.research_state === 'NEEDS_INPUT';
    const previewOpportunity = data.preview_opportunity || null;
    const previewResearchStatus = data.preview_research_status || 'NOT_RUN';
    const previewResearchMessage = data.preview_research_message || '';
    const testStarted = overview.running_experiments.length > 0 || overview.waiting_experiments.length > 0;
    const noMeasuredActivity = overview.growth_balance.acquisition_spend_usd <= 0
      && overview.paid_customers <= 0;
    const showActivation = noMeasuredActivity && !testStarted;

    $('activation-card').classList.toggle('hidden', !showActivation);
    ['performance-metrics', 'performance-overview', 'performance-finance'].forEach((id) => {
      $(id).classList.toggle('hidden', showActivation);
    });
    if (!showActivation) {
      activationAction = null;
      return;
    }

    const button = $('activation-primary');
    button.disabled = false;
    $('activation-heading').textContent = "Let's find your first users.";
    $('activation-copy').textContent = 'Partizan starts from your product, researches where people may already be and recommends the next useful move. You only add money or access when a specific move needs it.';
    $('activation-channel-title').textContent = 'Recommended first move';
    $('activation-channel-copy').textContent = 'Partizan will put the concrete action here as soon as research finds one.';
    setActivationStep('activation-product', true, false, 'Done');
    setActivationStep('activation-direction', true, false, 'Done');

    if (previewOpportunity) {
      $('activation-heading').textContent = 'Partizan found your first concrete move.';
      $('activation-copy').textContent = 'Review the researched opportunity below and take the smallest useful action. Funding or account access is only requested when this specific move needs it.';
      $('activation-research-title').textContent = 'One real opportunity researched';
      $('activation-research-copy').textContent = 'Public-web evidence appeared before Partizan asked you to fund anything.';
      setActivationStep('activation-budget', true, false, 'Done');
      const recommendedMove = String(previewOpportunity.recommended_action || '').trim();
      const signalToWatch = String(previewOpportunity.signal_to_watch || '').trim();
      $('activation-channel-title').textContent = 'Do this now';
      $('activation-channel-copy').textContent = signalToWatch
        ? `${recommendedMove} Watch: ${signalToWatch}`
        : recommendedMove;
      setActivationStep('activation-channel', false, true, 'Do now');
      setActivationStep('activation-limit', false, false, 'If needed');
      setActivationStep('activation-test', false, false, 'Next');
      $('activation-progress').textContent = '3 of 6';
      const maxCost = Number(previewOpportunity.estimated_cost_max_usd || 0);
      if (maxCost <= 0) {
        activationAction = 'opportunity';
        button.textContent = 'Open where to do this →';
        $('activation-note').textContent = `Recommended first move: ${previewOpportunity.recommended_action} No acquisition funding is required for this step.`;
      } else {
        activationAction = 'fund';
        button.textContent = `Set up this ${money(maxCost)} test →`;
        $('activation-note').textContent = `This specific move needs up to ${money(maxCost)}. Partizan will ask you to fund the test because the action is now concrete.`;
      }
      return;
    }

    if (
      previewResearchStatus === 'NEEDS_MORE_RESEARCH'
      || previewResearchStatus === 'UNAVAILABLE'
    ) {
      $('activation-heading').textContent = previewResearchStatus === 'UNAVAILABLE'
        ? financeText('Public sources were unavailable.', 'Открытые источники были недоступны.')
        : financeText('Search complete. No matching opportunity found.', 'Поиск завершён. Подходящих площадок нет.');
      $('activation-copy').textContent = 'The starting directions below are hypotheses, not proof. Keep the research going until Partizan can name a concrete public-web opportunity.';
      $('activation-research-title').textContent = 'Researching first opportunity';
      $('activation-research-copy').textContent = previewResearchStatus === 'UNAVAILABLE'
        ? 'Public-web evidence is temporarily unavailable. Partizan will not invent a result.'
        : 'Partizan has hypotheses, but it is waiting for stronger public evidence before naming an opportunity.';
      setActivationStep('activation-budget', false, true, 'Researching');
      setActivationStep('activation-channel', false, false, 'Waiting');
      setActivationStep('activation-limit', false, false, 'If needed');
      setActivationStep('activation-test', false, false, 'Later');
      $('activation-progress').textContent = '2 of 6';
      activationAction = 'preview-research';
      button.textContent = 'Keep researching →';
      $('activation-note').textContent = previewResearchMessage || 'Partizan needs stronger public evidence before it can recommend a concrete opportunity. No acquisition funding is required.';
      return;
    }

    $('activation-research-title').textContent = researchReady
      ? 'Market research ready'
      : 'Researching first opportunity';
    $('activation-research-copy').textContent = researchReady
      ? 'The broader research is ready to review.'
      : 'This older project predates evidence-first free research; Partizan will not treat its hypotheses as proof.';
    const current = !researchReady ? 'research' : 'recommendation';
    setActivationStep('activation-budget', researchReady, current === 'research', researchReady ? 'Done' : 'Next');
    setActivationStep('activation-channel', false, current === 'recommendation', researchReady ? 'Review' : 'Waiting');
    setActivationStep('activation-limit', false, false, 'If needed');
    setActivationStep('activation-test', false, false, 'Partizan');
    $('activation-progress').textContent = `${2 + Number(researchReady)} of 6`;

    if (needsInput) {
      activationAction = 'research';
      button.textContent = 'Answer one question →';
      $('activation-note').textContent = 'Partizan only asks when one product detail materially changes the research.';
      return;
    }
    if (!researchReady) {
      if (project.launch_unlocked) {
        activationAction = 'research';
        button.textContent = 'Start full market research →';
        $('activation-note').textContent = 'Your research-only Acquisition Plan already unlocks the full research.';
        return;
      }
      if (funded) {
        activationAction = 'research';
        button.textContent = 'Open included full market map →';
        $('activation-note').textContent = 'The full market map is included after a paid move funds the workspace. The acquisition budget itself remains for paid execution, not for buying research.';
        return;
      }
      $('activation-heading').textContent = 'Your next step: find one real opportunity.';
      $('activation-copy').textContent = 'Partizan already has starting hypotheses from your product. Now let it verify one concrete public-web opportunity before you fund or connect anything.';
      $('activation-research-title').textContent = 'Find one real opportunity';
      $('activation-research-copy').textContent = 'Partizan will research public-web evidence now instead of treating the starting hypotheses above as proof.';
      setActivationStep('activation-budget', false, true, 'Start');
      activationAction = 'preview-research';
      button.textContent = 'Find my first real opportunity →';
      $('activation-note').textContent = 'Free research. No acquisition funding or channel connection is required for this step.';
      return;
    }

    activationAction = 'research';
    button.textContent = 'See what Partizan found →';
    $('activation-note').textContent = 'Use the research to choose the smallest useful move. Add budget or access only if that specific move needs it.';
  };

  const friendlyBlockers = (overview, data) => {
    const items = [];
    if (overview.blockers.some((item) => item.includes('No autonomous execution channel'))) items.push('No execution channel is currently available. Partizan can keep researching; grant channel access only when you want to run a recommended action.');

    if (overview.blockers.some((item) => item.includes('Website or landing page'))) items.push('Add a live website or landing page before paid traffic starts.');
    if (overview.blockers.some((item) => item.includes('guardrails'))) items.push('Save the maximum cost per customer in Settings.');
    if (overview.blockers.some((item) => item.includes('Meta access'))) items.push('Connect Meta only if a recommended Instagram & Facebook action needs execution access.');
    if (overview.growth_balance.funded_usd > 0 && !overview.growth_balance.settlement_ready) items.push('Paid tests are paused until Partizan’s payment path is ready. Research and planning remain available.');
    return items.join(' ');
  };

  const statusText = (overview, project, data) => {
    if (overview.autopilot_status === 'PAUSED') return 'Partizan is paused.';
    const previewStatus = data.preview_research_status || 'NOT_RUN';
    const needsFirstOpportunity = !data.preview_opportunity
      && previewStatus === 'NOT_RUN'
      && project.research_state !== 'READY'
      && overview.growth_balance.acquisition_spend_usd <= 0
      && overview.paid_customers <= 0;
    if (needsFirstOpportunity) return 'Ready to research your first opportunity.';
    if (overview.autopilot_status === 'RESEARCHING') return 'Partizan is mapping your market.';
    if (overview.autopilot_status === 'ACTIVE') return 'Partizan is working on getting you customers.';
    if (overview.product_id) return 'Partizan is ready for the next acquisition step.';
    return 'Partizan is ready to keep researching before spend.';
  };

  const renderAccountNav = () => {
    $('account-email').textContent = account.email;
    $('account-nav').classList.remove('hidden');
    const switcher = $('project-switcher');
    switcher.innerHTML = account.projects.map((item) => {
      const label = `${item.market} · ${item.goal}`;
      const compact = label.length > 54 ? `${label.slice(0, 54)}…` : label;
      return `<option value="${escapeHtml(item.project_id)}">${escapeHtml(compact)}</option>`;
    }).join('');
    switcher.value = projectId || '';
    switcher.classList.toggle('hidden', account.projects.length < 2);
  };

  const setWorkspaceLoadingState = () => {
    $('workspace-loading-spinner').classList.remove('hidden');
    $('workspace-loading-title').textContent = 'Opening your Partizan workspace…';
    $('workspace-loading-copy').textContent = 'Your project, performance and channel controls are loading.';
    $('workspace-loading-actions').classList.add('hidden');
  };

  const showWorkspaceLoadFailure = (error) => {
    $('login-gate').classList.add('hidden');
    $('workspace').classList.add('hidden');
    $('loading').classList.remove('hidden');
    $('workspace-loading-spinner').classList.add('hidden');
    $('workspace-loading-title').textContent = 'We could not open your workspace.';
    $('workspace-loading-copy').textContent = error?.message
      || 'Partizan could not load this project. Try again in a moment.';
    $('workspace-loading-actions').classList.remove('hidden');
  };

  const showLoginGate = (message = '') => {
    setWorkspaceLoadingState();
    document.body.classList.remove('workspace-task-layout');
    $('loading').classList.add('hidden');
    $('workspace').classList.add('hidden');
    $('account-nav').classList.add('hidden');
    $('login-gate').classList.remove('hidden');
    if (message) showNotice(message, true);
  };

  const hideLoginGate = () => {
    setWorkspaceLoadingState();
    document.body.classList.add('workspace-task-layout');
    $('login-gate').classList.add('hidden');
    $('loading').classList.remove('hidden');
  };

  const renderActivity = (overview) => {
    const work = [];
    const actionLabel = (item) => {
      if (item.action_status === 'EXECUTED') return ['TELEGRAM', 'REDDIT'].includes(item.platform) ? 'Published · collecting results' : 'Launched · collecting results';
      if (item.action_status === 'FAILED') return 'Could not publish · check activity';
      if (item.action_status === 'PREPARED' || item.action_status === 'APPROVED') return 'Ready for review';
      return ({ RUNNING: 'In progress', DRAFT: 'Being prepared', PAUSED: 'Paused', COMPLETED: 'Completed' })[item.status] || 'Checking progress';
    };
    overview.running_experiments.forEach((item) => work.push({
      experimentId: item.experiment_id,
      title: `${item.platform} · ${item.action_type} · ${String(item.experiment_id).slice(0, 8)}`,
      detail: actionLabel(item),
    }));
    overview.waiting_experiments.forEach((item) => work.push({
      experimentId: item.experiment_id,
      title: `${item.platform} · ${item.action_type} · ${String(item.experiment_id).slice(0, 8)}`,
      detail: actionLabel(item),
    }));
    if (!work.length) {
      const autoEnabled = (workspace.channels || []).some((item) => item.mode === 'AUTO');
      work.push({
        title: !autoEnabled ? 'No Auto channel enabled' : (overview.product_id ? 'Comparing the first executable paths' : 'Waiting for market research'),
        detail: !autoEnabled
          ? 'Partizan can keep researching. Choose Auto in Channels when you want execution.'
          : (overview.growth_balance.funded_usd > 0 ? 'Partizan will surface the first eligible test here.' : 'Partizan keeps researching before spend. Add budget only when a concrete paid move needs it.'),
      });
    }
    $('current-work').innerHTML = work.map((item) => `<div data-experiment-id="${escapeHtml(item.experimentId || '')}"><strong>${escapeHtml(item.title)}</strong><span>${escapeHtml(item.detail)}</span></div>`).join('');

    const experiments = [...overview.running_experiments, ...overview.waiting_experiments];
    $('experiments').innerHTML = experiments.length
      ? experiments.map((item) => `<div data-experiment-id="${escapeHtml(item.experiment_id)}"><strong>${escapeHtml(item.platform)} · ${escapeHtml(item.action_type)} · ${escapeHtml(String(item.experiment_id).slice(0, 8))}</strong><span>${escapeHtml(actionLabel(item))}${item.budget_cap == null ? '' : ` · ${money(item.budget_cap)}`}</span></div>`).join('')
      : '<div><strong>No test yet</strong><span>Partizan will create the first eligible test after research and launch prerequisites are complete.</span></div>';
    $('decisions').innerHTML = overview.recent_decisions.length
      ? overview.recent_decisions.slice(0, 8).map((item) => `<div><strong>${escapeHtml(item.decision || item.outcome)}</strong><span>${escapeHtml(item.reasons[0] || item.kind)}</span></div>`).join('')
      : '<div><strong>Waiting for the first signal</strong><span>Acquisition and learning decisions will appear here.</span></div>';
  };

  const channelModeLabel = (mode) => ({ AUTO: 'Execution allowed', RESEARCH_ONLY: 'Research only', OFF: 'Off' })[mode] || mode;

  const channelModeOptions = (channel) => {
    const modes = channel.autonomous_execution_available
      ? [['AUTO', 'Allow execution'], ['RESEARCH_ONLY', 'Research only'], ['OFF', 'Off']]
      : [['RESEARCH_ONLY', 'Research only'], ['OFF', 'Off']];
    return modes.map(([value, label]) => `<option value="${value}"${channel.mode === value ? ' selected' : ''}>${label}</option>`).join('');
  };

  const renderChannels = (channels) => {
    const body = $('channels-table-body');
    body.innerHTML = channels.map((channel) => {
      const access = channel.platform === 'INSTAGRAM'
        ? (channel.connected ? 'Meta connected' : 'Meta not connected')
        : (channel.autonomous_execution_available ? 'Execution available' : 'Research surface');
      const spendClass = channel.spend_usd ? 'channel-metric' : 'channel-zero';
      return `<tr class="${channel.mode === 'OFF' ? 'channel-off' : ''}" data-platform="${escapeHtml(channel.platform)}">
        <td class="channel-name"><strong>${escapeHtml(channel.label)}</strong><small>${escapeHtml(access)}</small></td>
        <td><select class="channel-mode-select" data-platform="${escapeHtml(channel.platform)}" aria-label="${escapeHtml(channel.label)} mode">${channelModeOptions(channel)}</select></td>
        <td class="${spendClass}">${money(channel.spend_usd)}</td>
        <td class="${channel.paid_customers ? 'channel-metric' : 'channel-zero'}">${channel.paid_customers}</td>
        <td class="${channel.cac_usd == null ? 'channel-zero' : 'channel-metric'}">${channel.cac_usd == null ? '—' : money(channel.cac_usd)}</td>
        <td class="${channel.revenue_usd ? 'channel-metric' : 'channel-zero'}">${money(channel.revenue_usd)}</td>
        <td class="${channel.roas == null ? 'channel-zero' : 'channel-metric'}">${roas(channel.roas)}</td>
      </tr>`;
    }).join('');

    const snapshot = $('channel-snapshot');
    const ordered = [...channels].sort((a, b) => (b.spend_usd - a.spend_usd) || a.label.localeCompare(b.label));
    snapshot.innerHTML = ordered.length
      ? ordered.map((channel) => `<div class="channel-snapshot-row"><strong>${escapeHtml(channel.label)}</strong><span class="mode">${escapeHtml(channelModeLabel(channel.mode))}</span><span>${money(channel.spend_usd)} spent</span><span>${channel.cac_usd == null ? 'CAC —' : `CAC ${money(channel.cac_usd)}`}</span></div>`).join('')
      : '<div class="channel-snapshot-empty">No channel data yet.</div>';
  };

  const renderResearchDiagnostics = (diagnostics) => {
    const node = $('research-diagnostics');
    if (!node) return;
    const data = diagnostics && typeof diagnostics === 'object' ? diagnostics : {};
    const queries = Number(data.query_count || 0);
    if (!queries) {
      node.textContent = '';
      node.classList.add('hidden');
      return;
    }
    const hits = Number(data.search_hit_count || 0);
    const candidates = Number(data.normalized_candidate_count || 0);
    const searchErrors = Number(data.search_error_count || 0);
    const enrichmentErrors = Number(data.enrichment_error_count || 0);
    const errorTypes = Array.isArray(data.search_error_types)
      ? data.search_error_types.filter(Boolean).join(', ')
      : '';
    let diagnosis = '';
    if (searchErrors === queries) {
      diagnosis = `Search provider failed on all ${queries} attempts${errorTypes ? ` (${errorTypes})` : ''}.`;
    } else if (hits === 0) {
      diagnosis = 'The search provider returned no cited sources that cleared the evidence bar.';
    } else if (candidates === 0) {
      diagnosis = 'Search returned sources, but none normalized into a valid execution-platform target.';
    } else {
      diagnosis = 'Discovery returned usable targets; downstream execution eligibility determines what can run.';
    }
    const platformRows = Object.entries(data.platforms || {})
      .map(([platform, row]) => {
        const item = row || {};
        return `${platform}: ${Number(item.search_hits || 0)} hits / ${Number(item.normalized_candidates || 0)} targets / ${Number(item.search_errors || 0)} errors`;
      })
      .join(' · ');
    node.textContent = `Discovery diagnostic: ${queries} searches · ${hits} cited sources · ${candidates} usable targets · ${searchErrors} search errors · ${enrichmentErrors} enrichment errors. ${diagnosis}${platformRows ? ` ${platformRows}` : ''}`;
    node.classList.remove('hidden');
  };

  const renderResearchStatus = (project, overview, data) => {
    researchAction = 'full';
    renderResearchDiagnostics(data.research_diagnostics);
    $('research-state').classList.remove('good', 'warn');
    if (project.research_state === 'READY') {
      $('research-state').textContent = 'Ready';
      $('research-state').classList.add('good');
      $('research-title').textContent = 'Market mapped';
      $('research-copy').textContent = 'Partizan has mapped customer segments and broader acquisition opportunities. Research-only findings stay visible independently; execution still requires permission.';
      $('research-button').classList.add('hidden');
      return;
    }
    if (project.research_state === 'NEEDS_INPUT') {
      $('research-state').textContent = 'Needs one detail';
      $('research-state').classList.add('warn');
      $('research-title').textContent = 'One useful clarification is needed';
      $('research-copy').textContent = 'Partizan asks only when one product detail materially changes the research.';
      const hasPersistedClarification = Array.isArray(data.research_clarifications)
        && data.research_clarifications.length > 0;
      $('research-button').textContent = 'Continue research →';
      $('research-button').classList.toggle('hidden', hasPersistedClarification);
      return;
    }
    const previewResearchStatus = data.preview_research_status || 'NOT_RUN';
    const previewResearchMessage = data.preview_research_message || '';
    if (
      !data.preview_opportunity
      && (previewResearchStatus === 'NEEDS_MORE_RESEARCH' || previewResearchStatus === 'UNAVAILABLE')
    ) {
      researchAction = 'preview';
      $('research-state').textContent = previewResearchStatus === 'UNAVAILABLE'
        ? 'Research unavailable'
        : 'Needs more evidence';
      $('research-state').classList.add('warn');
      $('research-title').textContent = previewResearchStatus === 'UNAVAILABLE'
        ? 'Public-web research is temporarily unavailable'
        : financeText('Search complete. No matching opportunity found.', 'Поиск завершён. Подходящих площадок нет.');
      $('research-copy').textContent = previewResearchMessage || 'Partizan will not invent a named opportunity. Keep researching without adding acquisition funding.';
      $('research-button').textContent = 'Keep free research going →';
      $('research-button').classList.remove('hidden');
      return;
    }
    const researchEntitled = Boolean(project.launch_unlocked);
    $('research-state').textContent = researchEntitled
      ? 'Ready to expand'
      : (data.preview_opportunity ? 'Free proof ready' : 'Not started');
    $('research-title').textContent = researchEntitled
      ? 'Partizan can research the rest now'
      : (data.preview_opportunity ? 'One researched opportunity is already available' : 'Full market research is optional');
    $('research-copy').textContent = project.launch_unlocked
      ? (overview.growth_balance.funded_usd > 0
        ? 'Because a paid move funded the workspace, the full market map is included. Acquisition money remains for paid execution; research started before spend.'
        : 'Your research-only Acquisition Plan unlocks the full market map without an acquisition budget.')
      : 'You already received value before funding. The full market map is an optional research upgrade; add acquisition budget only when a specific recommended move needs paid budget.';
    $('research-button').textContent = 'Continue full research →';
    $('research-button').classList.toggle('hidden', !researchEntitled);
  };

  const financeText = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
  const renderFinanceSettings = (data) => {
    const confirmed = data.autonomous_spend_confirmed;
    const validTarget = Number.isFinite(data.target_max_cac) && data.target_max_cac > 0;
    const allowed = confirmed === true && validTarget;
    const status = $('paid-permission-state');
    status.textContent = allowed ? financeText('Permission granted', 'Разрешено')
      : confirmed === false ? financeText('Permission required', 'Требуется разрешение')
      : financeText('Status unavailable', 'Статус недоступен');
    status.classList.toggle('good', allowed);
    $('funding-scope').textContent = allowed
      ? financeText('The saved paid-test permission covers this deposit as well. Eligible automatic advertising can use the added funds.', 'Разрешение на рекламные тесты распространяется и на это пополнение. Добавленные деньги могут пойти на автоматическую рекламу.')
      : confirmed === false
      ? financeText('A deposit adds funds to the project. Automatic advertising needs separate permission. Other work can use funds under its existing settings.', 'Пополнение добавит деньги на баланс проекта. Для автоматической рекламы нужно отдельное разрешение. Другие работы могут использовать средства по действующим настройкам.')
      : financeText('A deposit adds funds under the project’s existing permissions. The paid-test permission could not be verified.', 'Пополнение добавит деньги на баланс проекта с действующими разрешениями. Проверить разрешение на рекламные тесты не удалось.');
    const balance = data.autopilot.growth_balance;
    const currency = new Intl.NumberFormat(document.documentElement.lang === 'ru' ? 'ru-RU' : 'en-US',
      {style:'currency', currency:'USD', maximumFractionDigits:6});
    const amount = value => Number.isFinite(value) ? currency.format(value) : '—';
    const cap = balance.launch_limit_usd;
    if (Number.isFinite(cap)) {
      $('funding-scope').textContent += ' ' + financeText(
        `Adding funds keeps the launch spending limit at ${amount(cap)}.`,
        `При пополнении лимит расходов на запуск останется равным ${amount(cap)}.`);
    }
    const confirmation = $('spend-confirm');
    if (confirmation.dataset.cap !== String(cap ?? '')) {
      confirmation.checked = false;
      confirmation.dataset.cap = String(cap ?? '');
    }
    $('balance-available').textContent = amount(balance.available_usd);
    $('balance-available').title = balance.reserved_usd > 0
      ? financeText(`${amount(balance.reserved_usd)} reserved for pending expenses and fees`,
        `${amount(balance.reserved_usd)} в резерве на предстоящие расходы и комиссии`) : '';
    $('balance-capacity').textContent = amount(balance.remaining_acquisition_capacity_usd);
    $('balance-used').textContent = amount(balance.used_usd);
    const settlementPending = balance.funded_usd > 0 && balance.settlement_ready === false;
    $('balance-note').textContent = settlementPending
      ? financeText('The payment system is not ready for automated advertising yet.', 'Платёжная система пока не готова к автоматической оплате рекламы.')
      : '';
    $('balance-note').classList.toggle('warning', settlementPending);
    const cac = $('max-cac');
    const saved = validTarget ? String(data.target_max_cac) : '';
    if (cac.dataset.project !== String(data.project.project_id)) $('fund-amount').value = '';
    if (cac.dataset.project !== String(data.project.project_id) || cac.dataset.saved !== saved) {
      cac.value = saved;
      cac.dataset.project = String(data.project.project_id);
      cac.dataset.saved = saved;
      $('spend-confirm').checked = false;
    }
  };
  window.addEventListener('partizan:languagechange', () => {
    if (workspace) renderFinanceSettings(workspace);
  });

  const acceptBudget = event => {
    if (projectId !== event.detail?.projectId || workspace?.project?.project_id !== projectId || !event.detail.balance) return;
    workspace.autopilot.growth_balance = event.detail.balance;
    renderFinanceSettings(workspace);
  };
  window.addEventListener('partizan:spending-limit-saved', acceptBudget);
  window.addEventListener('partizan:spending-limit-read', acceptBudget);

  const renderWorkspace = (data) => {
    workspace = data;
    account = data.account;
    const project = data.project;
    const overview = data.autopilot;
    $('workspace').dataset.autopilotStatus = overview.autopilot_status;
    const balance = overview.growth_balance;

    renderAccountNav();
    $('workspace-status').textContent = statusText(overview, project, data);
    $('workspace-summary').textContent = '';
    $('project-market').textContent = project.market;
    $('project-goal').textContent = project.goal;

    $('metric-balance').textContent = typeof balance.available_usd === 'number' && Number.isFinite(balance.available_usd)
      ? balance.available_usd.toLocaleString('en-US', {minimumFractionDigits:2, maximumFractionDigits:6}) : '—';
    $('metric-spend').textContent = money(balance.acquisition_spend_usd);
    $('metric-customers').textContent = String(overview.paid_customers);
    $('metric-cac').textContent = overview.cac_usd == null ? '—' : money(overview.cac_usd);
    $('metric-revenue').textContent = money(overview.revenue_usd);
    const partizanFees = Number(balance.management_fee_usd || 0) + Number(balance.execution_fee_usd || 0);
    $('metric-fee').textContent = money(partizanFees);
    $('metric-fee-note').textContent = balance.execution_fee_usd > 0
      ? `${balance.management_fee_pct}% of paid media + ${money(balance.execution_fee_usd)} channel execution`
      : `${balance.management_fee_pct}% of actual paid-media spend`;

    const funded = balance.funded_usd > 0;
    $('growth-balance-metric').classList.toggle('is-funded', funded);
    $('overview-fund-label').textContent = 'Add funds';
    const balanceBenefit = $('overview-balance-benefit');
    const balanceBenefitText = balanceBenefit ? balanceBenefit.querySelector('span') : null;
    if (balanceBenefitText) {
      balanceBenefitText.textContent = balance.reserved_usd > 0
        ? financeText(`${money(balance.reserved_usd)} reserved for pending expenses and fees`,
          `${money(balance.reserved_usd)} в резерве на предстоящие расходы и комиссии`)
        : funded
        ? 'Available for recommended paid tests'
        : 'Fund a recommended paid test when needed';
    }
    $('balance-state').textContent = funded ? 'Funded' : 'Not funded';
    $('balance-state').classList.toggle('good', funded);


    $('work-state').textContent = 'Saved';
    $('work-state').classList.remove('good');
    $('blockers').textContent = friendlyBlockers(overview, data);

    renderFinanceSettings(data);

    $('meta-state').textContent = overview.meta.connected ? 'Connected' : 'Not connected';
    $('meta-state').classList.toggle('good', overview.meta.connected);
    $('meta-detail').textContent = overview.meta.connected
      ? (overview.meta.ad_account_name || `Ad account ${overview.meta.ad_account_id}`)
      : 'Connect Meta only when a recommended Instagram & Facebook action needs execution access. Access alone never starts spend.';
    $('meta-connect').textContent = overview.meta.connected ? 'Reconnect Meta' : 'Connect Meta →';
    $('meta-connect').disabled = false;

    renderChannels(data.channels || []);
    renderActivity(overview);
    renderActivationPreview(
      data.preview_directions || [],
      data.preview_opportunity || null,
      data.preview_research_status || 'NOT_RUN',
      data.preview_research_message || '',
    );
    renderActivation(project, overview, data);
    $('activation-primary').toggleAttribute('data-free-preview', activationAction === 'preview-research'
      && ['NOT_CONFIGURED', 'RESEARCHING'].includes(overview.autopilot_status)
      && !project.launch_unlocked && overview.growth_balance.funded_usd === 0);

    const paused = overview.autopilot_status === 'PAUSED';
    // Legacy snapshots without an explicit setup flag still support normal resume.
    const needsResearch = paused && overview.setup_complete === false
      && ['NOT_STARTED', 'NEEDS_INPUT'].includes(project.research_state);
    $('pause-button').classList.toggle('hidden', paused || overview.autopilot_status === 'NOT_CONFIGURED' || overview.autopilot_status === 'RESEARCHING');
    $('resume-button').classList.toggle('hidden', !paused || needsResearch);
    if (needsResearch && !$('paused-research-button')) {
      const button = document.createElement('button');
      button.id = 'paused-research-button';
      button.type = 'button';
      button.className = 'button button-primary';
      button.textContent = 'Open research →';
      button.dataset.i18n = 'Открыть исследование →';
      button.addEventListener('click', revealResearch);
      $('resume-button').after(button);
    }
    $('paused-research-button')?.classList.toggle('hidden', !needsResearch);

    renderResearchStatus(project, overview, data);
    restorePreview(data);
    if (
      project.research_state === 'NEEDS_INPUT'
      && Array.isArray(data.research_clarifications)
      && data.research_clarifications.length
    ) {
      renderClarification(data.research_clarifications[0]);
    } else if (lastResearchResult) {
      renderResearch(lastResearchResult);
    } else {
      $('clarification').classList.add('hidden');
    }
    $('loading').classList.add('hidden');
    $('login-gate').classList.add('hidden');
    $('workspace').classList.remove('hidden');
    setActiveTab(activeTab);
  };

  const loadChannelControls = async data => {
    const requestedProject = data.project.project_id, generation = ++channelLoadGeneration;
    const current = () => account && projectId === requestedProject
      && new URLSearchParams(location.search).get('project') === requestedProject
      && workspace === data && generation === channelLoadGeneration;
    $('workspace').dataset.channelsBootPending = 'true';
    $('channel-snapshot').innerHTML = '<p role="status">Reading channel controls…</p>';
    if (data.channels_state !== 'LOADING') {
      data.channels = []; data.channels_state = 'LOADING';
      window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot', {detail:{projectId:requestedProject,data}}));
    }
    let channels;
    try {
      try {
        channels = await api(`/customer/workspace/${requestedProject}/channels`, {timeoutMs: CHANNEL_BOOT_TIMEOUT_MS});
      } catch (error) {
        if (!current() || error.status !== 408) throw error;
        $('channel-snapshot').innerHTML = '<p role="status">Channel controls are taking longer. Retrying once…</p>';
        channels = await api(`/customer/workspace/${requestedProject}/channels`, {timeoutMs: CHANNEL_BOOT_TIMEOUT_MS});
      }
      if (!current()) return;
      if (!Array.isArray(channels)) throw new Error('Invalid channel response');
      data.channels = channels; data.channels_state = 'READY';
      delete data.overview_channels;
      delete $('workspace').dataset.channelsBootPending;
      renderChannels(channels); renderActivity(data.autopilot);
    } catch (_) {
      if (!current()) return;
      data.channels = []; data.channels_state = 'UNAVAILABLE';
      delete data.overview_channels;
      $('channels-table-body').replaceChildren();
      $('channel-snapshot').innerHTML = '<p role="alert">Channel controls could not be read. Your results remain available.</p><button type="button" class="text-button" data-retry-channel-controls>Retry channel controls</button>';
    }
    if (!current()) return;
    window.dispatchEvent(new CustomEvent('partizan:workspace-ready', {detail:{projectId:requestedProject,data}}));
  };
  document.addEventListener('click', event => {
    if (event.target.closest('[data-retry-channel-controls]') && workspace && account)
      loadChannelControls(workspace);
  });

  const loadWorkspace = async ({ recoverTimeout = false } = {}) => {
    const generation = ++workspaceLoadGeneration;
    const requestedProject = projectId;
    const refreshing = workspace?.project?.project_id === requestedProject && !$('workspace').classList.contains('hidden');
    ++channelLoadGeneration;
    workspaceSnapshotReady = false;
    $('workspace').dataset.channelsBootPending = 'true';
    window.dispatchEvent(new CustomEvent('partizan:workspace-loading', {
      detail: { projectId: requestedProject, refreshing },
    }));
    let data;
    try {
      const read = () => api(`/customer/workspace/${requestedProject}`, { timeoutMs: WORKSPACE_BOOT_TIMEOUT_MS });
      data = await read().catch(error => {
        if (!recoverTimeout || error.status !== 408 || !account || projectId !== requestedProject || generation !== workspaceLoadGeneration) throw error;
        $('workspace-loading-copy').textContent = 'This project is taking longer to open. Retrying once…';
        return read();
      });
    } catch (error) {
      if (refreshing && account && projectId === requestedProject && generation === workspaceLoadGeneration) {
        window.dispatchEvent(new CustomEvent('partizan:workspace-refresh-failed', {
          detail: { projectId: requestedProject, accessLost: [401, 403, 404].includes(error.status) },
        }));
      }
      throw error;
    }
    if (!account || projectId !== requestedProject || generation !== workspaceLoadGeneration) return data;
    // Keep the last confirmed cards visible during a same-project refresh.
    // The management controls still wait for the fresh, authoritative read.
    if (workspace?.project?.project_id === requestedProject) {
      data.overview_channels = workspace.channels_state === 'READY' ? workspace.channels : workspace.overview_channels;
    }
    data.channels = []; data.channels_state = 'LOADING';
    renderWorkspace(data);
    workspaceSnapshotReady = true;
    window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot', {detail:{projectId:requestedProject,data}}));
    await loadChannelControls(data);
    return data;
  };

  const refreshWorkspaceWithoutResearch = async () => loadWorkspace();

  window.addEventListener('partizan:community-action-updated', (event) => {
    if (event.detail?.projectId && event.detail.projectId !== projectId) return;
    refreshWorkspaceWithoutResearch().catch((error) => showNotice(error.message, true));
  });

  const refreshProduct = event => {
    if (!account || !projectId || event.detail?.projectId !== projectId) return;
    // A saved report or a late response may still refer to the previous product.
    resetPreview();
    ++researchGeneration;
    lastResearchResult = null;
    for (const id of ['research-results', 'clarification']) {
      $(id).replaceChildren();
      $(id).classList.add('hidden');
    }
    $('research-progress').classList.add('hidden');
    $('research-button').disabled = false;
    $('resume-button').classList.add('hidden');
    refreshWorkspaceWithoutResearch().catch((error) => showNotice(error.message, true));
  };
  window.addEventListener('partizan:telegram-bot-updated', refreshProduct);
  window.addEventListener('partizan:product-confirmed', refreshProduct);

  const surfaceLabels = {
    EXECUTION_PLATFORM: 'Execution platform',
    CREATOR: 'Creator / influencer',
    MEDIA: 'Media / podcast / newsletter',
    PARTNERSHIP: 'Partnership / affiliate',
    SEARCH: 'Search / SEO',
    DIRECTORY: 'Directory / reviews',
    COMMUNITY: 'Public community',
  };
  const executionStatusLabels = {
    PARTIZAN_CONTROL_PLANE: 'Control-plane path',
    RESEARCH_ONLY: 'Research only',
    OUTREACH_POSSIBLE: 'Outreach possible',
    MANUAL_HANDOFF: 'Manual handoff',
  };
  const opportunitySurface = (item) => item.surface || 'EXECUTION_PLATFORM';
  const opportunityStatus = (item) => item.execution_status || (opportunitySurface(item) === 'EXECUTION_PLATFORM' ? 'PARTIZAN_CONTROL_PLANE' : 'RESEARCH_ONLY');
  const opportunityMeta = (item) => [
    surfaceLabels[opportunitySurface(item)] || opportunitySurface(item),
    item.platform,
    item.kind,
  ].filter(Boolean).join(' · ');
  const executionRequirement = (item) => item.execution_requirement || ({
    PARTIZAN_CONTROL_PLANE: 'A control-plane path is not authorization to execute. The channel still needs to be enabled, connected with the required identity/permissions, and pass normal safety checks.',
    RESEARCH_ONLY: 'Research finding only. This is not a connected channel and Partizan cannot execute it automatically.',
    OUTREACH_POSSIBLE: 'Partizan can prepare an outreach path, but sending still requires the normal outreach permissions and safety checks.',
    MANUAL_HANDOFF: 'Manual handoff is required before anything happens on this opportunity.',
  })[opportunityStatus(item)];
  const renderEvidence = (item) => {
    const evidence = Array.isArray(item.provenance) ? item.provenance.slice(0, 3) : [];
    if (!evidence.length) return '';
    return `<details><summary>Evidence · ${evidence.length}</summary>${evidence.map((source) => `<p>${source.url ? `<a href="${escapeHtml(source.url)}" target="_blank" rel="noopener">${escapeHtml(source.title || source.query || 'Source')}</a>` : `<strong>${escapeHtml(source.title || source.query || 'Source')}</strong>`}${source.snippet ? ` — ${escapeHtml(source.snippet)}` : ''}</p>`).join('')}</details>`;
  };
  const renderOpportunity = (item) => `<article class="result-card"><strong>${escapeHtml(item.title)}</strong><span>${escapeHtml(opportunityMeta(item))}</span><span>${escapeHtml(executionStatusLabels[opportunityStatus(item)] || opportunityStatus(item))}</span><p>${escapeHtml(item.rationale || 'Relevant acquisition opportunity')}</p><p>${escapeHtml(executionRequirement(item))}</p>${item.url ? `<a href="${escapeHtml(item.url)}" target="_blank" rel="noopener">Open ↗</a>` : ''}${renderEvidence(item)}</article>`;

  const visibleResearchOpportunities = (result) => {
    const channels = workspace && workspace.channels ? workspace.channels : [];
    const modes = new Map(channels.map((item) => [item.platform, item.mode]));
    return result.opportunities.filter((item) => {
      const surface = opportunitySurface(item);
      if (surface !== 'EXECUTION_PLATFORM') return true;
      return modes.get(String(item.platform || '').toUpperCase()) !== 'OFF';
    });
  };

  const renderClarification = (question) => {
    if (!question) return false;
    const generation = researchGeneration;
    const box = $('clarification');
    box.innerHTML = `<span class="eyebrow">One useful clarification</span><h3>${escapeHtml(question.question)}</h3><p>${escapeHtml(question.rationale)}</p><form id="clarification-form"><input id="clarification-answer" required placeholder="Your answer"><button class="button button-primary" type="submit">Continue →</button></form>`;
    box.classList.remove('hidden');
    $('research-results').classList.add('hidden');
    $('clarification-form').addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = event.submitter;
      const answer = $('clarification-answer').value.trim();
      if (!answer) return;
      button.disabled = true;
      try {
        const next = await api(`/customer/workspace/${projectId}/clarifications`, {
          method: 'POST',
          body: JSON.stringify({ question_id: question.question_id, answer }),
        });
        if (generation !== researchGeneration) return;
        renderResearch(next);
        await refreshWorkspaceWithoutResearch();
      } catch (error) {
        if (generation !== researchGeneration) return;
        showNotice(error.message, true);
        if (error.status === 503) {
          box.classList.add('hidden');
          await refreshWorkspaceWithoutResearch().catch(() => {});
        }
      } finally {
        button.disabled = false;
      }
    });
    return true;
  };

  const renderResearch = (result) => {
    lastResearchResult = result;
    if (result.state === 'NEEDS_INPUT') {
      renderClarification(result.clarifications[0]);
      return;
    }

    $('clarification').classList.add('hidden');
    const visible = visibleResearchOpportunities(result);
    const broadResearch = visible.filter((item) => opportunitySurface(item) !== 'EXECUTION_PLATFORM');
    const executionCandidates = visible.filter((item) => opportunitySurface(item) === 'EXECUTION_PLATFORM');
    const broadCards = broadResearch.length
      ? broadResearch.slice(0, 12).map(renderOpportunity).join('')
      : '<article class="result-card"><strong>No broad public-web findings yet</strong><p>Partizan will keep the research domain separate from execution channels and only surface evidence-backed findings.</p></article>';
    const executionCards = executionCandidates.length
      ? executionCandidates.slice(0, 12).map(renderOpportunity).join('')
      : '<article class="result-card"><strong>No enabled execution-platform candidates</strong><p>Research-only surfaces above stay visible. Change channel preferences only if you want Partizan to consider execution on supported platforms.</p></article>';
    const results = $('research-results');
    results.innerHTML = `<div><h3>Who Partizan would target first</h3><div class="result-grid">${result.icps.map((item) => `<article class="result-card"><strong>${escapeHtml(item.title)}</strong><span>${Math.round(item.score)}/100 fit</span><p>${escapeHtml(item.description)}</p></article>`).join('')}</div></div><div><h3>Broad research surfaces</h3><p>These are evidence-backed findings, not connected channels and not automatic execution permission.</p><div class="result-grid">${broadCards}</div></div><div><h3>Execution-platform candidates</h3><p>Only enabled supported platforms appear here. A control-plane path still requires integration/identity/permission and normal safety checks before execution.</p><div class="result-grid">${executionCards}</div></div>`;
    results.classList.remove('hidden');
  };

  const loadResearch = async (showProgress = true, { restore = false } = {}) => {
    const requestedProject = projectId;
    const generation = researchGeneration;
    if (showProgress) $('research-progress').classList.remove('hidden');
    $('research-button').disabled = true;
    try {
      const result = await api(`/customer/workspace/${requestedProject}/deep-research`, { method: 'POST' });
      if (!account || projectId !== requestedProject || generation !== researchGeneration) return result;
      renderResearch(result);
      // Restoring a ready research view on startup returns the saved report.
      // Reloading the workspace after that read needlessly refreshes Results.
      if (!restore || result.state !== 'READY') await refreshWorkspaceWithoutResearch();
      return result;
    } catch (error) {
      if (generation !== researchGeneration) return;
      showNotice(error.message, true);
      throw error;
    } finally {
      if (generation === researchGeneration) {
        $('research-progress').classList.add('hidden');
        $('research-button').disabled = false;
      }
    }
  };

  const handleCallbacks = async (initial) => {
    const growthState = params.get('growth_balance');
    const sessionId = params.get('session_id');
    if (growthState === 'success' && sessionId) {
      try {
        const overview = await api(`/customer/workspace/${projectId}/growth-balance/verify`, {
          method: 'POST',
          body: JSON.stringify({ session_id: sessionId }),
        });
        showNotice(`Acquisition budget funded. Available: ${money(overview.growth_balance.available_usd)}.`);
        window.history.replaceState({}, '', `/workspace?project=${encodeURIComponent(projectId)}`);
        await loadWorkspace();
        await loadResearch(true);
        setActiveTab('overview');
      } catch (error) {
        showNotice(error.message, true);
      }
    } else if (growthState === 'cancelled') {
      showNotice('acquisition budget checkout cancelled. No funds were added.');
      window.history.replaceState({}, '', `/workspace?project=${encodeURIComponent(projectId)}`);
    } else if (
      initial.project.launch_unlocked
      && initial.project.research_state === 'READY'
    ) {
      loadResearch(false, { restore: true }).catch(() => {});
    }

    const metaState = params.get('meta');
    if (metaState === 'connected') {
      try {
        setActiveTab('settings');
        window.dispatchEvent(new CustomEvent('partizan:reveal-control', { detail: { id: 'meta-options-form' } }));
        await loadMetaOptions();
        showNotice('Meta authorized. Choose the ad account Partizan should use.');
      } catch (error) {
        showNotice(error.message, true);
      }
    } else if (metaState === 'error') {
      setActiveTab('settings');
      window.dispatchEvent(new CustomEvent('partizan:reveal-control', { detail: { id: 'meta-options-form' } }));
      showNotice('Meta connection was not completed.', true);
    }
  };

  const openAccount = async (accountData) => {
    account = accountData;
    if (!account.projects.length) {
      window.location.replace('/start');
      return null;
    }
    if (!projectId) projectId = account.projects[0].project_id;
    if (!account.projects.some((item) => item.project_id === projectId)) {
      projectId = account.projects[0].project_id;
    }
    hideLoginGate();
    renderAccountNav();
    window.history.replaceState({}, '', `/workspace?project=${encodeURIComponent(projectId)}${window.location.search.includes('growth_balance=') || window.location.search.includes('meta=') ? `&${window.location.search.slice(1).replace(/^project=[^&]*&?/, '')}` : ''}${window.location.hash}`);
    try {
      const initial = await loadWorkspace({ recoverTimeout: true });
      await handleCallbacks(initial);
      return initial;
    } catch (error) {
      showWorkspaceLoadFailure(error);
      return null;
    }
  };

  $('workspace-login-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    button.textContent = 'Signing in…';
    try {
      const accountData = await api('/customer/account/login', {
        method: 'POST',
        body: JSON.stringify({
          email: $('workspace-login-email').value.trim(),
          password: $('workspace-login-password').value,
        }),
      });
      await openAccount(accountData);
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
      button.textContent = 'Sign in →';
    }
  });

  $('project-switcher').addEventListener('change', (event) => {
    const nextProject = event.target.value;
    if (!nextProject || nextProject === projectId) return;
    window.location.assign(`/workspace?project=${encodeURIComponent(nextProject)}`);
  });

  $('channels-table-body').addEventListener('change', async (event) => {
    const select = event.target.closest('.channel-mode-select');
    if (!select) return;
    const platform = select.dataset.platform;
    const mode = select.value;
    select.disabled = true;
    try {
      await api(`/customer/workspace/${projectId}/channels`, {
        method: 'PUT',
        body: JSON.stringify({ channels: [{ platform, mode }] }),
      });
      showNotice(`${platform === 'INSTAGRAM' ? 'Instagram & Facebook' : platform} set to ${channelModeLabel(mode)}.`);
      await loadWorkspace();
    } catch (error) {
      showNotice(error.message, true);
      await loadWorkspace().catch(() => {});
    } finally {
      select.disabled = false;
    }
  });

  $('overview-fund-button').addEventListener('click', openFundingControls);
  $('activation-primary').addEventListener('click', () => {
    if (preview || activationAction === 'preview-research') {
      retryPreviewResearch().catch(() => {});
      return;
    }
    if (activationAction === 'opportunity' && activationOpportunityUrl) {
      window.open(activationOpportunityUrl, '_blank', 'noopener,noreferrer');
      return;
    }
    if (activationAction === 'fund') {
      const recommended = Number(workspace?.preview_opportunity?.estimated_cost_max_usd || 0);
      if (recommended > 0) $('fund-amount').value = String(recommended);
      return openFundingControls();
    }
    if (activationAction === 'research') return openResearchControls();
  });

  $('fund-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = $('fund-button');
    const original = (window.PartizanLocale?.originalText(button) ?? button.textContent);
    button.disabled = true;
    button.textContent = financeText('Opening checkout…', 'Открываем страницу оплаты…');
    try {
      const result = await api(`/customer/workspace/${projectId}/growth-balance/checkout`, {
        method: 'POST',
        body: JSON.stringify({ amount_usd: Number($('fund-amount').value) }),
      });
      window.location.assign(result.checkout_url);
    } catch (error) {
      showNotice(error.message, true);
      button.disabled = false;
      button.textContent = original;
    }
  });

  $('max-cac').addEventListener('input', () => { $('spend-confirm').checked = false; });
  $('guardrail-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!event.currentTarget.reportValidity()) return;
    const button = event.submitter || event.currentTarget.querySelector('[type=submit]');
    button.disabled = true;
    try {
      await api(`/customer/workspace/${projectId}/autopilot`, {
        method: 'PUT',
        body: JSON.stringify({
          target_max_cac: Number($('max-cac').value),
          confirm_autonomous_spend: $('spend-confirm').checked,
        }),
      });
      $('spend-confirm').checked = false;
      showNotice(financeText('Paid-test permission saved.', 'Разрешение на рекламные тесты сохранено.'));
      await loadWorkspace();
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  const statusDialog = document.createElement('dialog');
  statusDialog.id = 'workspace-status-confirmation';
  statusDialog.className = 'workspace-evidence-dialog';
  statusDialog.setAttribute('aria-labelledby', 'workspace-status-confirmation-title');
  statusDialog.setAttribute('aria-describedby', 'workspace-status-confirmation-copy');
  statusDialog.innerHTML = `<form>
    <h2 id="workspace-status-confirmation-title"></h2>
    <p id="workspace-status-confirmation-copy"></p>
    <dl id="resume-permissions" data-i18n-ignore hidden></dl>
    <p role="alert" hidden></p>
    <div class="v3-actions">
      <button type="button" class="button button-secondary" data-status-cancel></button>
      <button type="submit" class="button button-primary"></button>
    </div>
  </form>`;
  document.body.append(statusDialog);

  const statusError = statusDialog.querySelector('[role="alert"]');
  const statusCancel = statusDialog.querySelector('[data-status-cancel]');
  const statusConfirm = statusDialog.querySelector('[type="submit"]');
  let statusChange = null;

  let resumeInfo = null;
  window.addEventListener('partizan:channel-launch-state', ({detail}) => {
    if (detail?.projectId !== projectId) return;
    resumeInfo = detail;
    if (statusChange?.status === 'ACTIVE') renderStatusConfirmation();
  });
  for (const event of ['partizan:workspace-loading', 'partizan:workspace-refresh-failed']) {
    window.addEventListener(event, () => {
      resumeInfo = null;
      if (statusChange?.status === 'ACTIVE') renderStatusConfirmation();
    });
  }

  function renderResumePermissions(pause) {
    const list = $('resume-permissions');
    list.replaceChildren();
    list.hidden = pause;
    if (pause) return;
    const t = financeText;
    const row = (label, value) => {
      const term = document.createElement('dt'), detail = document.createElement('dd');
      term.textContent = label;
      detail.textContent = value;
      list.append(term, detail);
    };
    const info = resumeInfo?.projectId === statusChange.projectId ? resumeInfo : null;
    const mode = info?.channel?.mode;
    const check = t('Check in Channels', 'Проверьте в «Каналах»');
    const off = t('Off', 'Выключено');
    if (mode === 'AUTO') {
      row('Telegram', t('Search enabled', 'Поиск включён'));
      const own = info.channel.publisher_mode === 'CLIENT_OWNED';
      const connected = own && !info.accountUnavailable && info.connectionStatus === 'ACTIVE';
      const granted = !info.automationUnavailable && info.automationStatus === 'ENABLED';
      const manual = info.channel.publisher_mode === 'MANUAL';
      row(t('Sender', 'Отправитель'), manual ? t('You publish manually', 'Вы публикуете вручную')
        : connected && info.username ? '@' + info.username.replace(/^@/, '')
        : connected && info.displayName || check);
      const disabled = ['PAUSED', 'DISABLED', 'REVOKED'].includes(info.automationStatus);
      const delivery = manual || disabled ? t('Automatic sending off', 'Автоотправка выключена')
        : !granted || !own ? check
        : info.reviewPolicy === 'REQUIRE_APPROVAL'
          ? t('Drafts only until you approve each text', 'Только черновики до согласования каждого текста')
        : info.reviewPolicy === 'AUTOMATIC'
          ? t('Automatic sending allowed after checks', 'После проверок разрешена автоотправка') : check;
      row(t('Messages', 'Сообщения'), delivery);
      row(t('Automatic joins', 'Автовступления'), disabled || (granted && info.groupJoins === false) ? off
        : granted && info.groupJoins === true ? t('Allowed, up to 3 per day', 'Разрешены, до 3 в сутки') : check);
      if (granted && Number.isInteger(info.dailyLimit)) {
        row(t('Publish limit per 24 hours', 'Лимит публикаций за 24 часа'), info.dailyLimit);
      }
    } else {
      row('Telegram', mode === 'OFF' ? off : mode === 'RESEARCH_ONLY' ? t('Research only', 'Только поиск') : check);
    }
    const balance = workspace?.autopilot?.growth_balance || {};
    const usd = new Intl.NumberFormat(document.documentElement.lang === 'ru' ? 'ru-RU' : 'en-US',
      {style:'currency', currency:'USD', maximumFractionDigits:6});
    if (Number.isFinite(balance.available_usd)) row(t('Available balance', 'Доступный баланс'), usd.format(balance.available_usd));
    if (Number.isFinite(balance.launch_limit_usd)) row(t('Launch spending limit', 'Лимит расходов на запуск'), usd.format(balance.launch_limit_usd));
  }

  function renderStatusConfirmation() {
    if (!statusChange) return;
    const { status, pending, error } = statusChange;
    const pause = status === 'PAUSED';
    $('workspace-status-confirmation-title').textContent = pause
      ? financeText('Pause this project?', 'Приостановить проект?')
      : financeText('Resume this project?', 'Возобновить работу проекта?');
    $('workspace-status-confirmation-copy').textContent = pause
      ? financeText('Partizan will stop automatic work and request a pause for active ads. You can still review drafts and see past results.',
        'Partizan остановит автоматическую работу и запросит приостановку активной рекламы. Черновики можно проверять вручную, а прошлые результаты доступны в кабинете.')
      : financeText('Automatic work can resume under your current channel permissions, balance and spending limits.',
        'Автоматическая работа возобновится с учётом разрешений каналов, баланса и лимитов расходов.');
    renderResumePermissions(pause);
    statusCancel.textContent = financeText('Cancel', 'Отмена');
    statusCancel.disabled = pending;
    statusConfirm.disabled = pending;
    statusConfirm.textContent = pending ? financeText('Updating…', 'Обновляем…') : pause
      ? financeText('Pause project', 'Приостановить проект')
      : financeText('Resume project', 'Возобновить проект');
    statusError.hidden = !error;
    statusError.textContent = error ? error() : '';
  }

  function closeStatusConfirmation() {
    const opener = statusChange?.opener;
    statusChange = null;
    statusDialog.close();
    if (opener?.isConnected && !opener.closest('.hidden, [hidden]')) opener.focus({preventScroll: true});
  }

  function requestStatusChange(status, event) {
    if (!account || !projectId || statusChange || event.currentTarget.classList.contains('hidden')) return;
    statusChange = {
      projectId,
      status,
      previousStatus: workspace?.autopilot?.autopilot_status,
      opener: document.activeElement?.closest('[data-activity-action]') || event.currentTarget,
      pending: false,
      error: null,
    };
    renderStatusConfirmation();
    statusDialog.showModal();
    statusCancel.focus();
  }

  statusCancel.addEventListener('click', closeStatusConfirmation);
  statusDialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    if (!statusChange?.pending) closeStatusConfirmation();
  });
  window.addEventListener('partizan:languagechange', renderStatusConfirmation);
  statusDialog.querySelector('form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const change = statusChange;
    if (!change || change.pending) return;
    if (!account || workspace?.project?.project_id !== change.projectId
        || (change.status === 'ACTIVE' && $('resume-button').classList.contains('hidden'))
        || workspace?.autopilot?.autopilot_status !== change.previousStatus) {
      change.error = () => financeText('The project status changed. Close this window and review its current status.',
        'Статус проекта изменился. Закройте окно и проверьте текущее состояние.');
      renderStatusConfirmation();
      return;
    }
    change.pending = true;
    change.error = null;
    renderStatusConfirmation();
    try {
      await api(`/customer/workspace/${encodeURIComponent(change.projectId)}/autopilot/status`, {
        method: 'POST',
        body: JSON.stringify({ status: change.status }),
      });
    } catch (error) {
      change.pending = false;
      change.error = () => window.PartizanLocale?.copy(error.message) || error.message;
      renderStatusConfirmation();
      statusConfirm.focus();
      return;
    }
    let refreshed = true;
    try {
      await loadWorkspace();
    } catch (_) {
      refreshed = false;
    }
    closeStatusConfirmation();
    if (refreshed) {
      showNotice(change.status === 'PAUSED'
        ? financeText('Partizan paused.', 'Partizan на паузе.')
        : financeText('Partizan resumed.', 'Работа Partizan возобновлена.'));
    } else {
      showNotice(financeText('The change was saved. Refresh the page to see the latest status.',
        'Изменение сохранено. Обновите страницу, чтобы увидеть актуальный статус.'), true);
    }
  });
  for (const [id, status] of [['pause-button', 'PAUSED'], ['resume-button', 'ACTIVE']]) {
    const trigger = $(id);
    trigger.setAttribute('aria-haspopup', 'dialog');
    trigger.addEventListener('click', (event) => requestStatusChange(status, event));
  }
  // A preview is started only by an explicit click. On reload, follow a running
  // preview using status reads, without resubmitting the original request.
  let preview = null;
  const previewActive = stage => stage === 'AUDIENCE' || stage === 'SEARCH';
  const currentPreview = run => preview === run && account && run.id === projectId
    && run.id === new URLSearchParams(location.search).get('project');
  const resetPreview = () => {
    if (!preview) return;
    window.clearTimeout(preview.timer);
    preview = null;
    delete $('activation-primary').dataset.previewStage;
    $('research-button').disabled = false;
  };
  const paintPreview = () => {
    if (!preview || !currentPreview(preview)) return;
    const stage = preview.stage;
    const label = stage === 'AUDIENCE'
      ? financeText('Preparing audience segments…', 'Формируем сегменты аудитории…')
      : stage === 'SEARCH' ? financeText('Searching public sources…', 'Ищем открытые площадки…')
      : stage === 'STARTING' ? financeText('Starting the search…', 'Запускаем поиск…')
      : stage === 'UNKNOWN' ? financeText('Check search status', 'Проверить статус поиска')
      : financeText('Checking search status…', 'Проверяем статус поиска…');
    const primary = $('activation-primary');
    primary.dataset.previewStage = stage;
    primary.disabled = $('research-button').disabled = stage !== 'UNKNOWN';
    primary.textContent = $('research-button').textContent = label;
    $('activation-heading').textContent = label;
    $('activation-copy').textContent = stage === 'UNKNOWN'
      ? financeText('We could not read the result. Check the status without restarting the search.',
        'Не удалось прочитать результат. Проверьте статус без повторного запуска.')
      : financeText('This can take a few minutes. You can return to this project later.',
        'Это может занять несколько минут. К проекту можно вернуться позже.');
    $('activation-note').textContent = $('activation-copy').textContent;
    if (researchAction === 'preview' || workspace?.project?.research_state === 'NOT_STARTED') {
      $('research-title').textContent = label;
      $('research-copy').textContent = $('activation-copy').textContent;
      $('research-state').textContent = stage === 'UNKNOWN'
        ? financeText('Check status', 'Проверить статус') : financeText('In progress', 'В процессе');
    }
  };
  const finishPreview = async run => {
    if (!currentPreview(run) || run.finishing) return;
    run.finishing = true;
    window.clearTimeout(run.timer);
    run.stage = 'CHECKING';
    paintPreview();
    try {
      await refreshWorkspaceWithoutResearch();
    } catch {
      if (!currentPreview(run)) return;
      run.finishing = false;
      run.stage = 'UNKNOWN';
      paintPreview();
    }
  };
  const schedulePreviewRead = run => {
    window.clearTimeout(run.timer);
    run.timer = window.setTimeout(async () => {
      if (!currentPreview(run) || run.finishing) return;
      try {
        const {stage} = await api(`/customer/workspace/${encodeURIComponent(run.id)}/preview-status`,
          {cache:'no-store', timeoutMs:10000});
        if (!currentPreview(run) || run.finishing) return;
        if (stage === 'IDLE') {
          // A status GET can overtake a slow POST before it reaches the service.
          if (!run.submitting || run.observed) return finishPreview(run);
        } else if (previewActive(stage)) {
          run.observed = true;
          run.stage = stage;
          paintPreview();
        } else throw new Error('Invalid preview status');
      } catch {
        if (!currentPreview(run) || run.finishing) return;
        run.stage = run.submitting ? 'CHECKING' : 'UNKNOWN';
        paintPreview();
        if (!run.submitting) return;
      }
      schedulePreviewRead(run);
    }, 5000);
  };
  const restorePreview = data => {
    if (preview && (!currentPreview(preview) || preview.finishing)) resetPreview();
    if (!preview && previewActive(data.preview_stage)) {
      preview = {id:projectId, stage:data.preview_stage, observed:true};
      schedulePreviewRead(preview);
    }
    paintPreview();
  };
  window.addEventListener('partizan:languagechange', paintPreview);
  const retryPreviewResearch = async () => {
    if (preview) {
      if (preview.stage === 'UNKNOWN') await finishPreview(preview);
      return;
    }
    if (!account || !projectId || projectId !== new URLSearchParams(location.search).get('project')
        || workspace?.project?.project_id !== projectId || workspace.project.understanding_confirmed === false) return;
    const run = preview = {id:projectId, stage:'STARTING', submitting:true};
    paintPreview();
    schedulePreviewRead(run);
    try {
      const result = await api(`/customer/workspace/${projectId}/preview-research`, {
        method: 'POST', timeoutMs: 5 * 60 * 1000,
      });
      if (!currentPreview(run) || run.finishing) return;
      if (result.free_opportunity) {
        showNotice('Partizan found a concrete public-web opportunity with evidence.');
      } else {
        showNotice(result.research_message || 'Partizan still needs stronger public evidence.');
      }
    } catch (error) {
      if (!currentPreview(run) || run.finishing) return;
      if (error.status !== 408 && error.message !== 'PREVIEW_ALREADY_RUNNING') showNotice(error.message, true);
    }
    run.submitting = false;
    await finishPreview(run);
  };

  $('research-button').addEventListener('click', () => {
    if (preview || researchAction === 'preview') {
      retryPreviewResearch().catch(() => {});
      return;
    }
    loadResearch(true).catch(() => {});
  });

  $('meta-connect').addEventListener('click', async () => {
    const button = $('meta-connect');
    button.disabled = true;
    try {
      const result = await api(`/customer/workspace/${projectId}/meta/connect`, { method: 'POST' });
      window.location.assign(result.authorization_url);
    } catch (error) {
      showNotice(error.message, true);
      button.disabled = false;
    }
  });

  const loadMetaOptions = async () => {
    metaOptions = await api(`/customer/workspace/${projectId}/meta/options`);
    if (!metaOptions.ad_accounts.length) {
      showNotice('Meta connected, but no manageable ad accounts were returned.', true);
      return;
    }
    $('meta-account').innerHTML = metaOptions.ad_accounts.map((item) => `<option value="${escapeHtml(item.account_id)}">${escapeHtml(item.name)}${item.currency ? ` · ${escapeHtml(item.currency)}` : ''}</option>`).join('');
    renderMetaPages();
    $('meta-options-form').classList.remove('hidden');
  };

  const renderMetaPages = () => {
    if (!metaOptions) return;
    const pages = metaOptions.pages_by_ad_account[$('meta-account').value] || [];
    $('meta-page').innerHTML = pages.map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)}</option>`).join('');
  };
  $('meta-account').addEventListener('change', renderMetaPages);
  $('meta-options-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      await api(`/customer/workspace/${projectId}/meta/connection`, {
        method: 'POST',
        body: JSON.stringify({
          ad_account_id: $('meta-account').value,
          page_id: $('meta-page').value,
          country_codes: [$('meta-country').value.trim().toUpperCase()],
        }),
      });
      $('meta-options-form').classList.add('hidden');
      window.history.replaceState({}, '', `/workspace?project=${encodeURIComponent(projectId)}`);
      showNotice('Meta connected to this Partizan project.');
      await loadWorkspace();
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  const signOut = async () => {
    try { await api('/customer/account/logout', { method: 'POST' }); } catch (_) { /* ignore */ }
    resetPreview();
    account = null;
    workspace = null;
    projectId = null;
    $('guardrail-form').reset();
    $('fund-form').reset();
    delete $('max-cac').dataset.project;
    lastResearchResult = null;
    window.history.replaceState({}, '', '/workspace');
    showLoginGate();
  };

  $('logout-button').addEventListener('click', signOut);
  $('workspace-loading-signout').addEventListener('click', signOut);
  $('workspace-loading-retry').addEventListener('click', async () => {
    if (!account || !projectId) {
      showLoginGate();
      return;
    }
    setWorkspaceLoadingState();
    $('loading').classList.remove('hidden');
    try {
      const initial = await loadWorkspace({ recoverTimeout: true });
      await handleCallbacks(initial);
    } catch (error) {
      showWorkspaceLoadFailure(error);
    }
  });

  const bootstrap = async () => {
    try {
      const accountData = await api('/customer/account/me');
      await openAccount(accountData);
    } catch (error) {
      if (error.status === 401) {
        showLoginGate();
        return;
      }
      showLoginGate(error.message);
    }
  };

  bootstrap().catch((error) => showLoginGate(error.message));
})();
