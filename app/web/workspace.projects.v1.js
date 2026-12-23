(() => {
  const escapeHtml = (value) => String(value == null ? '' : value).replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
  })[char]);

  let workspaceSnapshot = null;
  const projectTypeLabels = {
    WEBSITE_PRODUCT: 'Website / product',
    TELEGRAM_COMMUNITY: 'Telegram channel / group',
    SOCIAL_ACCOUNT: 'Social account',
    APP: 'App',
    BUSINESS_SERVICE: 'Business / service',
    OTHER: 'Other',
  };
  const projectTypeLabel = project => project.project_type === 'TELEGRAM_COMMUNITY'
    && /^https:\/\/t\.me\/[a-z][a-z0-9_]{1,28}bot\/?$/i.test(project.reference_url || '')
      ? 'Telegram bot' : projectTypeLabels[project.project_type] || 'Project';
  const telegramInvite = url => /^https?:\/\/(?:www\.)?(?:t\.me|telegram\.me)\/(?:\+|joinchat\/)/i.test(url || '');

  const api = async (path, options = {}) => {
    const headers = new Headers(options.headers || {});
    if (options.body != null) headers.set('Content-Type', 'application/json');
    const response = await fetch(path, { ...options, headers, credentials: 'same-origin' });
    let payload = {};
    try { payload = await response.json(); } catch (_) { payload = {}; }
    if (!response.ok) throw new Error(payload.detail || `Request failed (${response.status})`);
    return payload;
  };

  const normalizeUrl = (value) => {
    const trimmed = value.trim();
    if (!trimmed) return null;
    return /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`;
  };

  const currentProjectId = () => new URLSearchParams(window.location.search).get('project');

  const syncRecommendedMoveCta = () => {
    const channelStep = document.getElementById('activation-channel');
    const channelTitle = document.getElementById('activation-channel-title');
    const primary = document.getElementById('activation-primary');
    if (!channelStep || !channelTitle || !primary) return;

    const body = channelStep.querySelector(':scope > div') || channelStep.querySelector('div');
    if (!body) return;
    const actionable = channelStep.classList.contains('current')
      && (window.PartizanLocale?.originalText(channelTitle) ?? channelTitle.textContent).trim() === 'Do this now';
    let inline = document.getElementById('activation-inline-primary');

    if (!actionable) {
      if (inline) inline.remove();
      return;
    }

    if (!inline) {
      inline = document.createElement('button');
      inline.id = 'activation-inline-primary';
      inline.className = 'button button-primary';
      inline.type = 'button';
      inline.style.marginTop = '8px';
      inline.style.justifySelf = 'start';
      inline.style.maxWidth = '100%';
      inline.addEventListener('click', () => primary.click());
      body.appendChild(inline);
    }

    const primaryLabel = (window.PartizanLocale?.originalText(primary) ?? primary.textContent);
    if ((window.PartizanLocale?.originalText(inline) ?? inline.textContent) !== primaryLabel) inline.textContent = primaryLabel;
    if (inline.disabled !== primary.disabled) inline.disabled = primary.disabled;
    inline.setAttribute('aria-label', `Next step: ${primaryLabel.replace(/→/g, '').trim()}`);
  };

  const installRecommendedMoveCta = () => {
    const activationCard = document.getElementById('activation-card');
    if (!activationCard || activationCard.dataset.inlineCtaInstalled === 'true') return;
    activationCard.dataset.inlineCtaInstalled = 'true';
    const observer = new MutationObserver(syncRecommendedMoveCta);
    observer.observe(activationCard, {
      subtree: true,
      childList: true,
      characterData: true,
      attributes: true,
      attributeFilter: ['class', 'disabled'],
    });
    syncRecommendedMoveCta();
  };

  const channelDisplayLabel = (platform, fallback = '') => ({
    INSTAGRAM: 'Facebook & Instagram',
    FACEBOOK: 'Facebook & Instagram',
    TELEGRAM: 'Telegram',
    REDDIT: 'Reddit',
    TIKTOK: 'TikTok',
    GOOGLE: 'Google',
    YOUTUBE: 'YouTube',
    LINKEDIN: 'LinkedIn',
    X: 'X / Twitter',
    TWITTER: 'X / Twitter',
  })[String(platform || '').toUpperCase()] || fallback || String(platform || '').replaceAll('_', ' ');

  const inferredOpportunityPlatform = (opportunity) => {
    if (!opportunity) return null;
    const explicit = String(opportunity.platform || '').trim().toUpperCase();
    if (explicit) return explicit;
    const haystack = [opportunity.url, opportunity.title, opportunity.rationale]
      .filter(Boolean)
      .join(' ')
      .toLowerCase();
    if (haystack.includes('t.me/') || haystack.includes('telegram')) return 'TELEGRAM';
    if (haystack.includes('reddit.com') || haystack.includes('reddit')) return 'REDDIT';
    if (haystack.includes('instagram.com') || haystack.includes('facebook.com') || haystack.includes('meta')) return 'INSTAGRAM';
    if (haystack.includes('tiktok.com') || haystack.includes('tiktok')) return 'TIKTOK';
    if (haystack.includes('youtube.com') || haystack.includes('youtu.be')) return 'YOUTUBE';
    if (haystack.includes('linkedin.com')) return 'LINKEDIN';
    return null;
  };

  const distributionChannelCards = (data, channels) => {
    const opportunity = data.preview_opportunity || null;
    const recommendedPlatform = inferredOpportunityPlatform(opportunity);
    const byPlatform = new Map();

    channels.forEach((channel) => {
      byPlatform.set(String(channel.platform || '').toUpperCase(), {
        platform: String(channel.platform || '').toUpperCase(),
        label: channelDisplayLabel(channel.platform, channel.label),
        channel,
        recommended: false,
        opportunity: null,
      });
    });

    if (opportunity) {
      const platform = recommendedPlatform || 'RESEARCH_OPPORTUNITY';
      const existing = byPlatform.get(platform);
      if (existing) {
        existing.recommended = true;
        existing.opportunity = opportunity;
      } else {
        byPlatform.set(platform, {
          platform,
          label: recommendedPlatform
            ? channelDisplayLabel(recommendedPlatform)
            : (opportunity.surface === 'COMMUNITY' ? 'Community' : 'Researched opportunity'),
          channel: null,
          recommended: true,
          opportunity,
        });
      }
    }

    return Array.from(byPlatform.values()).sort((a, b) => {
      if (a.recommended !== b.recommended) return a.recommended ? -1 : 1;
      return a.label.localeCompare(b.label);
    });
  };

  const manualResearchPath = (item) => !item.channel || !item.channel.autonomous_execution_available;

  const channelSetupCopy = (item) => {
    if (manualResearchPath(item) && item.opportunity) {
      return 'Partizan found a real opportunity here. No account or acquisition budget needs to be connected for this path.';
    }
    if (manualResearchPath(item)) {
      return 'Research-only channel. Automatic execution is not available yet, so there is no account setup to complete.';
    }
    if (item.channel.connected) {
      return 'Execution is available and the required account is already connected. You still choose the channel mode before Partizan acts.';
    }
    return 'Partizan can execute here after you choose the channel and connect the access this channel needs.';
  };

  const focusOverviewChannelControl = (item) => {
    const channelsTab = document.querySelector('.tab-button[data-tab="channels"]');
    if (channelsTab) channelsTab.click();
    window.setTimeout(() => {
      const row = document.querySelector(`#channel-snapshot [data-platform="${CSS.escape(item.channel.platform)}"]`);
      if (!row) return;
      row.scrollIntoView({ behavior: 'smooth', block: 'center' });
      row.classList.add('journey-channel-focus');
      window.setTimeout(() => row.classList.remove('journey-channel-focus'), 1800);
      const control = row.querySelector('.channel-connect-button, .channel-toggle');
      if (!control) return;
      if (item.channel.platform === 'INSTAGRAM' && !item.channel.connected && control.matches('.channel-connect-button')) {
        control.click();
        return;
      }
      window.setTimeout(() => control.focus(), 250);
    }, 0);
  };

  const openChannelChoice = (item) => {
    if (manualResearchPath(item)) {
      if (item.opportunity && item.opportunity.url) {
        window.open(item.opportunity.url, '_blank', 'noopener,noreferrer');
        return;
      }
      const activityTab = document.querySelector('.tab-button[data-tab="activity"]');
      if (activityTab) activityTab.click();
      window.dispatchEvent(new CustomEvent('partizan:reveal-control', { detail: { selector: '.research-card' } }));
      const researchCard = document.querySelector('.research-card');
      if (researchCard) researchCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }
    focusOverviewChannelControl(item);
  };

  const renderDistributionJourney = async () => {
    const projectId = currentProjectId();
    const activationCard = document.getElementById('activation-card');
    const list = activationCard?.querySelector('.customer-journey-list');
    if (!projectId || !activationCard || !list || activationCard.classList.contains('hidden')) return;

    let data;
    let channels;
    try {
      if (workspaceSnapshot?.projectId === projectId) {
        data = workspaceSnapshot.data;
        if (data.channels_state && data.channels_state !== 'READY') return;
        channels = data.channels || [];
      } else {
        [data, channels] = await Promise.all([
          api(`/customer/workspace/${encodeURIComponent(projectId)}`),
          api(`/customer/workspace/${encodeURIComponent(projectId)}/channels`),
        ]);
      }
      if (projectId !== currentProjectId()) return;
    } catch (_) {
      return;
    }

    // The base workspace refreshes its activation steps on every channel update.
    // Render the customer journey in its own list so those targets stay mounted.
    activationCard.querySelector('.activation-list:not(.customer-journey-list)').hidden = true;
    list.hidden = false;
    const project = data.project || {};
    const researchComplete = Boolean(data.preview_opportunity) || project.research_state === 'READY';
    const cards = researchComplete ? distributionChannelCards(data, channels || []) : [];
    const actionPanel = activationCard.querySelector('.activation-action-primary');
    const progress = document.getElementById('activation-progress');

    if (project.understanding_confirmed === false) {
      document.getElementById('activation-heading').textContent = 'Review your product.';
      document.getElementById('activation-copy').textContent =
        'Partizan prepared the product details. Confirm or correct them before it researches your audience.';
      if (progress) progress.textContent = '1 of 3';
      if (actionPanel) actionPanel.classList.add('hidden');
      list.innerHTML = '<li class="current customer-journey-stage"><span class="activation-index">1</span>' +
        '<div><strong>Understand your product</strong><small>Review what Partizan understood.</small></div>' +
        '<button id="activation-review-product" class="button button-primary" type="button">Review product</button></li>';
      document.getElementById('activation-review-product').addEventListener('click', () => {
        const entry = document.getElementById('workspace-project-entry');
        if (entry) entry.click();
        else document.querySelector('.tab-button[data-tab="settings"]')?.click();
        const card = document.getElementById('project-details-card');
        if (card?.savedPending) card.showProductRescan(card.savedPending);
        card?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
      return;
    }

    document.getElementById('activation-heading').textContent = researchComplete
      ? 'Choose how you want to reach customers.'
      : 'Partizan is finding where your customers already are.';
    document.getElementById('activation-copy').textContent = researchComplete
      ? 'Research comes first. Now choose the channel you want to use. Partizan will ask for money, an account or permission only after that choice, and only if that channel actually needs it.'
      : 'Partizan starts from your product and researches real distribution opportunities before asking you to connect a channel or add acquisition budget.';

    if (progress) progress.textContent = researchComplete ? '2 of 3' : '1 of 3';
    if (actionPanel) actionPanel.classList.toggle('hidden', researchComplete);

    list.innerHTML = `
      <li class="complete customer-journey-stage">
        <span class="activation-index">1</span>
        <div><strong>Understand your product</strong><small>Partizan uses the product you already built, who it is for and what outcome you want.</small></div>
        <span class="activation-step-state">Done</span>
      </li>
      <li class="${researchComplete ? 'complete' : 'current'} customer-journey-stage">
        <span class="activation-index">2</span>
        <div><strong>Find where customers are</strong><small>${researchComplete
          ? 'Partizan found real distribution evidence before asking you to connect or fund anything.'
          : 'Partizan researches communities, platforms and other places where your buyers may already be.'}</small></div>
        <span class="activation-step-state">${researchComplete ? 'Done' : 'Now'}</span>
      </li>
      <li id="customer-journey-channel-stage" class="${researchComplete ? 'current' : ''} customer-journey-stage customer-journey-channel-stage">
        <span class="activation-index">3</span>
        <div class="customer-journey-channel-body">
          <strong>Choose how you want to reach them</strong>
          <small>${researchComplete
            ? 'Pick the channel you want Partizan to help with. Setup appears only after you choose.'
            : 'Channel choice appears after Partizan has evidence. No blind setup first.'}</small>
          ${researchComplete ? '<div id="distribution-channel-choice" class="distribution-channel-grid"></div>' : ''}
        </div>
        <span class="activation-step-state">${researchComplete ? 'Now' : 'Waiting'}</span>
      </li>`;

    if (!researchComplete) return;

    const choice = document.getElementById('distribution-channel-choice');
    if (!choice) return;
    choice.innerHTML = cards.length
      ? cards.map((item, index) => {
        const estimatedCost = Number((item.opportunity && item.opportunity.estimated_cost_max_usd) || 0);
        const manual = manualResearchPath(item);
        const setupLabel = manual
          ? (item.opportunity && item.opportunity.url ? `Open ${item.label} opportunity` : `Review ${item.label}`)
          : (item.channel.connected ? `Use ${item.label}` : `Connect ${item.label}`);
        const evidence = item.opportunity
          ? `<p class="distribution-channel-evidence">${escapeHtml(item.opportunity.rationale || item.opportunity.recommended_action || '')}</p>`
          : '<p class="distribution-channel-evidence">Available acquisition channel. Partizan will only use it after you choose the mode and complete any required connection.</p>';
        const cost = estimatedCost > 0
          ? `<span class="distribution-channel-cost">Paid move · up to $${estimatedCost.toLocaleString('en-US')}</span>`
          : '<span class="distribution-channel-cost">No acquisition funding required now</span>';
        return `<article class="distribution-channel-card${item.recommended ? ' recommended' : ''}" data-journey-channel-index="${index}">
          <div class="distribution-channel-card-head"><strong>${escapeHtml(item.label)}</strong>${item.recommended ? '<span>Partizan recommends</span>' : '<span>Available option</span>'}</div>
          ${evidence}
          <p class="distribution-channel-setup">${escapeHtml(channelSetupCopy(item))}</p>
          ${cost}
          <button class="button ${item.recommended ? 'button-primary' : 'button-secondary'} distribution-channel-button" type="button" data-journey-channel-button="${index}">${escapeHtml(setupLabel)} →</button>
        </article>`;
      }).join('')
      : '<article class="distribution-channel-empty"><strong>Research is ready, but no channel option is executable yet.</strong><p>Review the research in Activity. Partizan will not ask you to connect a random platform without evidence.</p></article>';

    choice.querySelectorAll('[data-journey-channel-button]').forEach((button) => {
      button.addEventListener('click', () => {
        const item = cards[Number(button.dataset.journeyChannelButton)];
        if (item) openChannelChoice(item);
      });
    });
  };

  const renderModal = () => {
    if (document.getElementById('new-project-modal')) return;
    const modal = document.createElement('div');
    modal.id = 'new-project-modal';
    modal.className = 'project-modal hidden';
    modal.setAttribute('aria-hidden', 'true');
    modal.innerHTML = `
      <div class="project-modal-backdrop" data-close-new-project></div>
      <section class="project-modal-card" role="dialog" aria-modal="true" aria-labelledby="new-project-title">
        <div class="project-modal-head">
          <div><span class="eyebrow">New project</span><h2 id="new-project-title">What are you growing?</h2></div>
          <button class="project-modal-close" type="button" data-close-new-project aria-label="Close">×</button>
        </div>
        <p class="project-modal-copy">Create a separate workspace with its own channels, budget, research and performance.</p>
        <form id="new-project-form" class="project-form">
          <div class="project-form-grid two">
            <label><span>Project name</span><input id="new-project-name" maxlength="120" required placeholder="My Telegram channel"></label>
            <label><span>What is it?</span><select id="new-project-type" required>${Object.entries(projectTypeLabels).map(([value, label]) => `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`).join('')}</select></label>
          </div>
          <label><span>Link <small>optional</small></span><input id="new-project-url" inputmode="url" placeholder="https://example.com or t.me/channel"></label>
          <label><span>What do you offer and to whom?</span><textarea id="new-project-brief" minlength="20" maxlength="6000" required placeholder="Describe the product, channel, community or service and who should care about it."></textarea></label>
          <div class="project-form-grid two">
            <label><span>Market</span><input id="new-project-market" maxlength="160" required placeholder="United States"></label>
            <label><span>Goal</span><select id="new-project-goal" required><option>Get paying customers</option><option>Grow subscribers</option><option>Generate qualified leads</option><option>Drive purchases</option><option>Grow an audience</option></select></label>
          </div>
          <label class="project-budget-field"><span>Test budget</span><div><b>$</b><input id="new-project-budget" type="number" min="1" max="100000" step="1" value="1000" required></div></label>
          <div id="new-project-error" class="project-form-error hidden"></div>
          <div class="project-modal-actions"><button type="button" class="button button-secondary" data-close-new-project>Cancel</button><button id="new-project-submit" type="submit" class="button button-primary">Create project →</button></div>
        </form>
      </section>`;
    document.body.appendChild(modal);
  };

  const openModal = () => {
    const modal = document.getElementById('new-project-modal');
    modal.classList.remove('hidden');
    modal.setAttribute('aria-hidden', 'false');
    document.body.classList.add('project-modal-open');
    window.setTimeout(() => document.getElementById('new-project-name').focus(), 0);
  };

  const closeModal = () => {
    const modal = document.getElementById('new-project-modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('project-modal-open');
    const error = document.getElementById('new-project-error');
    error.textContent = '';
    error.classList.add('hidden');
  };

  const ensureProjectDetailsCard = () => {
    if (document.getElementById('project-details-card')) return;
    const settings = document.querySelector('[data-tab-panel="settings"]');
    if (!settings) return;
    const card = document.createElement('section');
    card.id = 'project-details-card';
    card.className = 'panel project-details-card';
    card.innerHTML = `
      <div class="section-head project-details-head"><div><span class="eyebrow">Project</span><h2 id="project-details-name">Project details</h2></div><span id="project-details-type" class="status-pill">Project</span></div>
      <div class="project-detail-grid">
        <div><span>Link</span><strong id="project-details-link">—</strong></div>
        <div><span>Market</span><strong id="project-details-market">—</strong></div>
        <div><span>Goal</span><strong id="project-details-goal">—</strong></div>
        <div><span>Test budget</span><strong id="project-details-budget">—</strong></div>
      </div>
      <div class="project-description-block"><span>Description</span><p id="project-details-brief">—</p></div>
      <section class="product-rescan-panel" id="product-rescan-panel">
        <div class="product-rescan-head">
          <div><strong>Product card</strong><p>Review what Partizan understands about your product. Edit it whenever your offer changes.</p></div>
          <button id="product-rescan-start" class="button button-secondary" type="button">Edit product</button>
          <button id="product-change-bot" class="button button-secondary hidden" type="button">Change destination to a Telegram bot</button>
          <button id="product-card-refresh-source" class="button button-secondary" type="button">Update from link</button>
        </div>
        <div id="product-card-summary" class="product-rescan-inference"></div>
        <p id="product-rescan-status" class="product-rescan-status" aria-live="polite"></p>
        <form id="product-rescan-form" class="product-rescan-form hidden">
          <input type="hidden" id="product-rescan-scan-id">
          <fieldset id="product-bot-fields" class="product-rescan-group product-rescan-advanced-fields hidden" disabled>
            <legend data-ui-copy>New Telegram bot</legend>
            <p class="product-rescan-disclaimer">Saving replaces the product link and description. New research will be needed. The project stays paused. Tracking and publishing settings stay the same. Enter the bot details manually.</p>
            <label><span data-ui-copy>Public bot link or username</span><input id="product-bot-url" required autocomplete="off" pattern="(?:@|https://t\\.me/)[A-Za-z][A-Za-z0-9_]{1,28}[bB][oO][tT]" maxlength="45" placeholder="@example_bot" aria-describedby="product-bot-format"></label>
            <small id="product-bot-format" data-ui-copy>Use @example_bot or https://t.me/example_bot without extra parameters.</small>
            <label><span data-ui-copy>Product name</span><input id="product-bot-name" required minlength="2" maxlength="120"></label>
            <label><span data-ui-copy>What the bot does</span><textarea id="product-bot-description" required minlength="20" maxlength="2000" rows="3"></textarea></label>
            <label><span data-ui-copy>Who it is for</span><input id="product-bot-audience" required minlength="8" maxlength="500"></label>
            <label><span data-ui-copy>What people get</span><textarea id="product-bot-value" required minlength="12" maxlength="1600" rows="2"></textarea></label>
          </fieldset>
          <fieldset id="product-current-fields" class="product-rescan-group">
            <p id="product-rescan-source" class="product-rescan-source"></p>
            <p id="product-rescan-evidence" class="product-rescan-evidence hidden"></p>
            <label class="product-rescan-main-field"><span>What are you promoting?</span><textarea id="product-rescan-description" minlength="20" maxlength="2000" rows="3" required placeholder="Describe what your product helps people do"></textarea><small>Partizan prepares the details. Correct anything it misunderstood.</small></label>
            <div class="product-rescan-inference">
              <span class="product-rescan-overline">What Partizan understood</span>
              <div><b>For whom</b><p id="product-rescan-inferred-audience"></p></div>
              <div><b>What they get</b><p id="product-rescan-inferred-value"></p></div>
              <p id="product-rescan-inference-notice" class="product-rescan-inference-notice"></p>
            </div>
            <details id="product-rescan-advanced" class="product-rescan-advanced">
              <summary>Adjust additional details (optional)</summary>
              <div class="product-rescan-advanced-fields">
                <label><span>Product name</span><input id="product-rescan-name" minlength="2" maxlength="120" required></label>
                <label><span>What people get</span><textarea id="product-rescan-value" maxlength="1600" rows="2"></textarea></label>
                <label><span>Who it is for</span><input id="product-rescan-audience" maxlength="500"></label>
                <label><span>Product type</span><input id="product-card-type" maxlength="160"></label>
                <label><span>Need it addresses</span><textarea id="product-card-problem" maxlength="1600" rows="2"></textarea></label>
                <label><span>Ways to use it (one per line)</span><textarea id="product-card-use-cases" rows="3"></textarea></label>
              </div>
            </details>
          </fieldset>
          <label class="product-rescan-main-field">
            <span data-ui-copy>Telegram search and message languages</span>
            <select id="product-search-languages" aria-describedby="product-search-note">
              <option value="" data-ui-copy>Use product defaults</option>
              <option value="ru" data-ui-copy>Russian</option>
              <option value="en" data-ui-copy>English</option>
              <option value="ru,en" data-ui-copy>Russian and English</option>
            </select>
            <small id="product-search-note">Selected languages apply to search and messages across all accounts. Each message must match the discussion.</small>
          </label>
          <label class="product-change-reason"><span>Why this correction? Optional</span><input id="product-change-reason" maxlength="1000" placeholder="What changed or needed correcting"></label>
          <p class="product-rescan-disclaimer">Review and save your product details. Your updates guide future audience research and writing.</p>
          <section id="product-edit-impact" class="hidden" data-i18n-ignore tabindex="-1" aria-labelledby="product-impact-heading"></section>
          <div id="product-rescan-error" class="project-form-error hidden" role="alert"></div>
          <div class="product-rescan-actions">
            <button id="product-rescan-cancel" class="button button-secondary" type="button">Cancel</button>
            <button id="product-rescan-confirm" class="button button-primary" type="submit" data-i18n-ignore>Confirm product details</button>
            <button id="product-impact-save" class="button button-primary hidden" type="submit" data-i18n-ignore></button>
          </div>
        </form>
      </section>
      <details class="product-voice-panel" aria-labelledby="product-voice-title">
        <summary class="product-voice-head">
          <strong id="product-voice-title">Generated character &amp; tone</strong>
          <span id="product-voice-status" role="status">Loading saved voice…</span>
        </summary>
        <p class="product-voice-hint">Saved writing style, not the wording of your Telegram messages. Previous versions remain visible for review.</p>
        <div id="product-voice-versions"></div>
      </details>
      <div class="project-danger-zone">
        <div><strong>Delete project</strong><span>Remove this project from your workspace. Financial and experiment records are retained for audit integrity.</span></div>
        <button id="delete-project-button" class="project-delete-button" type="button">Delete project</button>
      </div>
      <div id="project-delete-confirm" class="project-delete-confirm hidden">
        <div><strong id="project-delete-confirm-title">Delete this project?</strong><span>This cannot be undone from the customer workspace.</span></div>
        <div><button id="project-delete-cancel" class="button button-secondary" type="button">Cancel</button><button id="project-delete-confirm-button" class="project-delete-confirm-button" type="button">Yes, delete project</button></div>
      </div>`;
    const ownerActions = document.getElementById('settings-owner-actions');
    if (ownerActions) card.prepend(ownerActions);
    settings.appendChild(card);

    const evidenceNav = document.createElement('nav');
    evidenceNav.className = 'project-evidence-nav';
    evidenceNav.setAttribute('aria-label', 'Project card sections');
    for (const name of ['Product', 'Sources', 'History']) {
      const button = document.createElement('button');
      button.type = 'button'; button.textContent = name;
      button.dataset.projectView = name.toLowerCase();
      button.addEventListener('click', () => {
        card.dataset.projectView = name.toLowerCase();
        evidenceNav.querySelectorAll('button').forEach(node => {
          if (node === button) node.setAttribute('aria-current', 'page');
          else node.removeAttribute('aria-current');
        });
      });
      evidenceNav.append(button);
    }
    evidenceNav.firstElementChild.setAttribute('aria-current', 'page');
    card.dataset.projectView = 'product';
    card.querySelector('.project-details-head').after(evidenceNav);
    const sources = document.createElement('section'); sources.className = 'project-evidence-sources';
    const history = document.createElement('section'); history.className = 'project-evidence-history';
    card.append(sources, history);
    const message = (parent, value, authored = false) => {
      const p = document.createElement('p');
      p.setAttribute(authored ? 'data-i18n-ignore' : 'data-ui-copy', '');
      p.textContent = value; parent.append(p);
    };
    // Prefixes are interface labels, but the saved text/identifiers are historical data.
    const labeledMessage = (parent, label, value) => {
      const p = document.createElement('p');
      const prefix = document.createElement('span');
      prefix.setAttribute('data-ui-copy', ''); prefix.textContent = label;
      const content = document.createElement('span');
      content.setAttribute('data-i18n-ignore', ''); content.textContent = ' ' + value;
      p.append(prefix, content); parent.append(p);
    };
    const evidenceDate = value => {
      if (!value) return 'Date not recorded';
      const date = new Date(value);
      return Number.isFinite(date.getTime()) && /(?:Z|[+-]\d{2}:\d{2})$/i.test(String(value))
        ? date.toLocaleString('en-GB', {dateStyle:'medium', timeStyle:'short', timeZone:'UTC'}) + ' UTC'
        : String(value);
    };
    card.renderProjectEvidence = (data) => {
      card.savedProductEvidence = data;
      card.savedPending = data?.pending?.status === 'PENDING' && data.pending_review_current !== false
        ? data.pending : null;
      document.getElementById('product-change-bot').classList.toggle('hidden', data?.can_correct_telegram_bot !== true);
      window.dispatchEvent(new CustomEvent('partizan:product-evidence-ready',{detail:{projectId:card.dataset.projectId,data}}));
      sources.replaceChildren(); history.replaceChildren();
      let impact = card.querySelector('.product-impact-status');
      if (!impact) { impact=document.createElement('p');impact.className='product-impact-status';card.querySelector('.product-rescan-panel').prepend(impact); }
      impact.hidden=data?.dependent_research_status !== 'REFRESH_REQUIRED';
      impact.textContent='Product facts changed. Dependent research needs fresh evidence; historical actions keep their saved basis. A completed strategy reassessment is not yet recorded.';
      const original = data?.history?.original_submission;
      if (data?.history?.original_submission_available && original) {
        const h = document.createElement('h3'); h.textContent = 'Your original input'; sources.append(h);
        message(sources, `Preserved · ${evidenceDate(original.recorded_at)} · Project creator`);
        if (original.description) message(sources, original.description, true);
        else message(sources, 'No description supplied.');
        if (original.product_link) labeledMessage(sources, 'Submitted product link:', telegramInvite(original.product_link) ? 'Telegram' : original.product_link);
        if (original.website_url && !telegramInvite(original.website_url) && original.website_url !== original.product_link) labeledMessage(sources, 'Submitted website:', original.website_url);
      } else {
        message(sources, 'Original submission was not separately captured. The current project description is not an immutable original.');
        message(sources, 'You can review the current product on the Product tab. Future confirmations will retain versions; an old original cannot be reconstructed automatically.');
      }
      if (data?.history?.earliest_saved_input) {
        const h = document.createElement('h3'); h.textContent = 'Earliest saved input'; sources.append(h);
        message(sources, data.history.earliest_saved_input, true);
      }
      const versions = data?.history?.versions || [];
      if (!versions.length) message(history, 'No saved product versions available. Review and confirm the product on the Product tab to establish a version for future changes.');
      versions.forEach((version, index) => {
        const item = document.createElement('details');
        const title = document.createElement('summary');
        title.textContent = `Saved snapshot ${index + 1} · ${evidenceDate(version.confirmed_at)}`;
        item.append(title);
        if (version.revision_id) labeledMessage(item, 'Revision:', version.revision_id);
        else message(item, 'Revision not recorded.');
        message(item, version.changed_by ? 'Changed by the project owner.' : 'Author was not recorded.');
        if (version.reason) labeledMessage(item, 'Reason:', version.reason);
        else message(item, 'Change reason was not recorded.');
        const previous = versions[index - 1]?.facts;
        Object.entries(version.facts || {}).forEach(([key, value]) => {
          if (previous && JSON.stringify(previous[key]) === JSON.stringify(value)) return;
          const heading = document.createElement('h4'); heading.setAttribute('data-ui-copy', ''); heading.textContent = key.replaceAll('_', ' '); item.append(heading);
          const showFact = (label, v) => {
            const printable = Array.isArray(v) ? v.join('; ') : String(v ?? '');
            if (label) {
              if (v == null) {
                const p = document.createElement('p');
                p.setAttribute('data-ui-copy', ''); p.textContent = label + ' Not established'; item.append(p);
              } else labeledMessage(item, label, printable);
            } else message(item, v == null ? 'Not established' : printable, v != null);
          };
          if (previous) showFact('Before:', previous[key]);
          showFact(previous ? 'After:' : '', value);
        });
        history.append(item);
      });
    };
    card.renderProjectEvidence(null);

    const renderSavedVoices = (voice) => {
      const container = document.getElementById('product-voice-versions');
      const status = document.getElementById('product-voice-status');
      if (!container || !status) return;
      container.replaceChildren();
      const versions = voice && Array.isArray(voice.versions) ? voice.versions : [];
      if (!versions.length) {
        status.textContent = 'Not generated yet';
        const note = document.createElement('p');
        note.className = 'product-voice-hint';
        note.textContent = 'No writing style has been generated for this product yet.';
        container.appendChild(note);
        return;
      }
      status.textContent = voice.status === 'REVIEW_REQUIRED'
        ? 'Review needed · previous voice saved' : 'Saved voice versions: ' + versions.length;
      const addDetail = (parent, label, value) => {
        const wrapper = document.createElement('div');
        wrapper.className = 'product-voice-detail';
        const heading = document.createElement('b');
        heading.setAttribute('data-ui-copy', '');
        heading.textContent = label;
        const content = document.createElement('p');
        content.setAttribute('data-i18n-ignore', '');
        content.textContent = value || '—';
        wrapper.append(heading, content);
        parent.appendChild(wrapper);
      };
      versions.forEach((version) => {
        const profile = version.character || {};
        const item = document.createElement('details');
        item.className = 'product-voice-version';
        item.open = version.version_id === voice.active_version_id;
        const summary = document.createElement('summary');
        const heading = document.createElement('strong');
        heading.setAttribute('data-ui-copy', '');
        heading.textContent = 'Version ' + version.version + ' · ' +
          (version.status === 'PREVIOUS_VOICE_REVIEW_REQUIRED' ? 'Previous, needs review'
            : version.status === 'ASSIGNED_VOICE' ? 'Saved assigned voice'
              : version.status === 'UNREVIEWED_CANDIDATE' ? 'Candidate, not selected'
                : 'Previous candidate');
        const tone = document.createElement('span');
        tone.setAttribute(profile.default_tone ? 'data-i18n-ignore' : 'data-ui-copy', '');
        tone.textContent = profile.default_tone || 'No tone in this profile';
        summary.append(heading, tone);
        item.appendChild(summary);
        const body = document.createElement('div');
        body.className = 'product-voice-body';
        addDetail(body, 'Character', profile.character_summary);
        addDetail(body, 'Default tone', profile.default_tone);
        addDetail(body, 'Speaking traits', (profile.speech_traits || []).join('\n'));
        addDetail(body, 'Adaptation', (profile.adaptation_rules || []).join('\n'));
        addDetail(body, 'Complete style instruction', profile.style_instruction);
        addDetail(body, 'Why Partizan derived this voice', profile.derivation_summary);
        addDetail(body, 'Source fields', (profile.fact_refs || []).join(', '));
        const examples = Array.isArray(profile.examples) ? profile.examples : [];
        examples.forEach((sample, index) => addDetail(
          body,
          'Generated example ' + (index + 1) + ' · ' + (sample.surface || 'sample') +
            ' (not a published message)',
          (sample.context || '') + '\n' + (sample.message || ''),
        ));
        const metadata = document.createElement('p');
        metadata.className = 'product-voice-metadata';
        const label = document.createElement('span');
        label.setAttribute('data-ui-copy', ''); label.textContent = 'Version ID:';
        const identifier = document.createElement('span');
        identifier.setAttribute('data-i18n-ignore', '');
        identifier.textContent = ' ' + version.version_id + ' · ' + version.generator_prompt_version + ' · ';
        const match = document.createElement('span');
        match.setAttribute('data-ui-copy', '');
        match.textContent = version.source_matches_current_product
          ? 'Product source matches' : 'Product source has changed';
        metadata.append(label, identifier, match);
        body.appendChild(metadata);
        item.appendChild(body);
        container.appendChild(item);
      });
    };
    card.renderSavedVoices = renderSavedVoices;
    const refreshSavedVoices = async (projectId) => {
      const card = document.getElementById('project-details-card');
      if (!projectId || !card || card.dataset.projectId !== String(projectId)) return;
      const current = await api(
        `/customer/account/projects/${encodeURIComponent(projectId)}/product`,
      );
      if (card.dataset.projectId === String(projectId)) renderSavedVoices(current.voice);
    };
    const rescanStart = document.getElementById('product-rescan-start');
    const rescanForm = document.getElementById('product-rescan-form');
    const rescanStatus = document.getElementById('product-rescan-status');
    const rescanError = document.getElementById('product-rescan-error');
    let rescanInitial = {};
    const renderProductSummary = (product) => {
      const summary = document.getElementById('product-card-summary');
      summary.replaceChildren();
      if (!product) {
        summary.textContent = 'Review the prepared product details below to finish setup.';
        return;
      }
      const legacy = /^Promoted asset:/i.test(product.description || '');
      const missing = [];
      if (legacy) {
        const note=document.createElement('p'); note.className='product-impact-status';
        note.textContent='The saved legacy description includes setup metadata and needs review. Your current project description is shown below; these are not newly confirmed product facts.'; summary.append(note);
      }
      [['Product', legacy ? document.getElementById('project-details-name').textContent : product.name], ['What it does', legacy ? document.getElementById('project-details-brief').textContent : product.description],
        ['Type', product.product_type], ['Need it addresses', product.problem_or_desire],
        ['What people get', /^Promoted asset:/i.test(product.value_proposition || '') ? null : product.value_proposition], ['Audience in saved understanding', (product.known_audience || []).join('; ')],
        ['Ways to use it', (product.use_cases || []).join('; ')],
        ['Audience hypotheses · not verified', (product.customer_hypotheses || []).join('; ')],
        ['Distinctive value', product.usp], ['Language', product.language],
        ...(product.telegram_search_languages?.length
          ? [['Telegram search and message languages', product.telegram_search_languages.join(' + ').toUpperCase()]] : []),
        ['Pricing context', product.pricing_model || product.price]].forEach(([label, value]) => {
        if (!value) {missing.push(label);return;}
        const field = document.createElement('div');
        const heading = document.createElement('b');
        const text = document.createElement('p');
        heading.textContent = label;
        text.setAttribute(value ? 'data-i18n-ignore' : 'data-ui-copy', '');
        text.textContent = value || 'Not established yet';
        field.append(heading, text);
        summary.appendChild(field);
      });
      if(missing.length){const note=document.createElement('p');note.className='v3-meta';note.textContent='Not established yet: '+missing.join(', ')+'. Review the prepared clarification or edit the product.';summary.append(note);}
    };
    card.renderProductSummary = renderProductSummary;
    const searchLanguages = document.getElementById('product-search-languages');
    const currentFields = document.getElementById('product-current-fields');
    const botFields = document.getElementById('product-bot-fields');
    const changeBot = document.getElementById('product-change-bot');
    const refreshSourceButton = document.getElementById('product-card-refresh-source');
    const cancel = document.getElementById('product-rescan-cancel');
    const confirm = document.getElementById('product-rescan-confirm');
    const save = document.getElementById('product-impact-save');
    const impact = document.getElementById('product-edit-impact');
    const t = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
    const analysisError = error => String(error.message).includes('PRODUCT_ANALYSIS_UNAVAILABLE')
      ? t('Analysis is unavailable. Your saved details are unchanged. Try again later.',
        'Анализ временно недоступен. Сохранённые сведения не изменились. Попробуйте позже.')
      : error.message;
    let draftVersion = 0;
    let activeDraft = null;
    let reviewed = null;
    const setBusy = busy => {
      for (const control of [rescanStart, changeBot, refreshSourceButton, confirm, save, cancel]) control.disabled = busy;
    };
    const closeEditor = () => {
      draftVersion++;
      activeDraft = reviewed = null;
      impact.replaceChildren();
      impact.classList.add('hidden');
      rescanForm.classList.add('hidden');
      rescanStart.textContent = card.savedPending ? 'Review prepared clarification' : 'Edit product';
      setBusy(false);
    };
    card.closeProductEditor = closeEditor;
    window.addEventListener('partizan:workspace-loading', ({detail}) => {
      if (detail?.projectId && detail.projectId !== card.dataset.projectId) closeEditor();
    });
    window.addEventListener('partizan:workspace-refresh-failed', ({detail}) => {
      if (detail?.accessLost && detail.projectId === card.dataset.projectId) closeEditor();
    });
    const showRescan = (draft, changeDestination = false) => {
      if (!draft || draft.status !== 'PENDING' || confirm.disabled) return;
      if (draft.project_id && draft.project_id !== card.dataset.projectId) return;
      if (changeDestination && card.savedProductEvidence?.can_correct_telegram_bot !== true) return;
      activeDraft = draft;
      reviewed = null;
      draftVersion++;
      currentFields.disabled = changeDestination;
      currentFields.classList.toggle('hidden', changeDestination);
      botFields.disabled = !changeDestination;
      botFields.classList.toggle('hidden', !changeDestination);
      botFields.querySelectorAll('input, textarea').forEach(field => { field.value = ''; });
      searchLanguages.value = (draft.proposed.telegram_search_languages
        ?? card.savedProductEvidence?.product?.telegram_search_languages ?? []).join(',');
      rescanInitial = { ...draft.proposed };
      document.getElementById('product-change-reason').value = '';
      document.getElementById('product-rescan-scan-id').value = draft.scan_id;
      rescanForm.classList.remove('hidden');
      rescanStatus.textContent = changeDestination ? '' : 'Review the short description and confirm when ready.';
      rescanError.classList.add('hidden');
      if (changeDestination) {
        renderReview();
        document.getElementById('product-bot-url').focus();
        return;
      }
      document.getElementById('product-rescan-name').value = draft.proposed.name || '';
      document.getElementById('product-rescan-description').value = draft.proposed.description || '';
      document.getElementById('product-rescan-value').value = draft.proposed.value_proposition || '';
      document.getElementById('product-rescan-audience').value = draft.proposed.known_audience || '';
      document.getElementById('product-card-type').value = draft.proposed.product_type || '';
      document.getElementById('product-card-problem').value = draft.proposed.problem_or_desire || '';
      document.getElementById('product-card-use-cases').value = (draft.proposed.use_cases || []).join('\n');
      const inferredFields = [
        ['product-rescan-inferred-value', draft.proposed.value_proposition],
        ['product-rescan-inferred-audience', draft.proposed.known_audience],
      ];
      for (const [id, value] of inferredFields) {
        const field = document.getElementById(id);
        field.toggleAttribute('data-i18n-ignore', Boolean(value));
        field.toggleAttribute('data-ui-copy', !value);
        field.textContent = value || 'Not enough source information yet.';
      }
      const sourceStatus = draft.source_status || '';
      document.getElementById('product-rescan-source').textContent = sourceStatus === 'PUBLIC_SOURCE_READ'
        ? 'Product page checked. Review the proposed changes before saving.'
        : sourceStatus === 'SOURCE_UNAVAILABLE' ? 'The page is unavailable. Your saved details remain available.'
          : 'Based on your description and available product information.';
      const evidence = document.getElementById('product-rescan-evidence');
      evidence.replaceChildren();
      if (draft.source_excerpt) {
        const label = document.createElement('span'); label.setAttribute('data-ui-copy', '');
        label.textContent = 'Public evidence:';
        const excerpt = document.createElement('span'); excerpt.setAttribute('data-i18n-ignore', '');
        excerpt.textContent = ' ' + draft.source_excerpt;
        evidence.append(label, excerpt);
      }
      evidence.classList.toggle('hidden', !draft.source_excerpt);
      const inference = document.getElementById('product-rescan-inference-notice');
      inference.toggleAttribute('data-i18n-ignore', Boolean(draft.inference_notice));
      inference.toggleAttribute('data-ui-copy', !draft.inference_notice);
      inference.textContent = draft.inference_notice || ((draft.proposed.customer_hypotheses || []).length
          ? 'Audience suggestions are hypotheses for you to review.'
          : 'Missing facts are shown as not established yet.');
      document.getElementById('product-rescan-advanced').open = !draft.can_confirm;
      renderReview();
    };
    card.showProductRescan = showRescan;

    const openProductDraft = async (refreshSource = false, changeDestination = false) => {
      const projectId = card.dataset.projectId;
      if (!projectId || rescanStart.disabled) return;
      resetReview();
      const version = ++draftVersion;
      setBusy(true);
      rescanStart.textContent = refreshSource ? 'Updating…' : 'Opening…';
      rescanError.classList.add('hidden');
      try {
        const draft = await api(
          `/customer/account/projects/${encodeURIComponent(projectId)}/product/draft`,
          { method: 'POST', body: JSON.stringify({ refresh_source: refreshSource }) },
        );
        if (version !== draftVersion || card.dataset.projectId !== projectId) return;
        card.savedPending = draft;
        setBusy(false);
        rescanStart.textContent = 'Edit product';
        showRescan(draft, changeDestination);
      } catch (error) {
        if (version !== draftVersion) return;
        setBusy(false);
        rescanStatus.textContent = analysisError(error);
        rescanStart.textContent = 'Edit product';
      }
    };
    rescanStart.addEventListener('click', () => card.savedPending ? showRescan(card.savedPending) : openProductDraft(false));
    changeBot.addEventListener('click', () => {
      if (card.savedProductEvidence?.can_correct_telegram_bot !== true) return;
      if (card.savedPending) showRescan(card.savedPending, true);
      else openProductDraft(false, true);
    });
    refreshSourceButton.addEventListener('click', () => openProductDraft(true));
    cancel.addEventListener('click', () => {
      closeEditor();
      rescanStatus.textContent = 'No product changes applied.';
    });
    const collectProductEdits = () => {
      const languages = searchLanguages.value ? searchLanguages.value.split(',') : [];
      const reason = document.getElementById('product-change-reason').value.trim();
      const base = {scan_id: document.getElementById('product-rescan-scan-id').value};
      if (reason) base.change_reason = reason;
      if (!botFields.disabled) return {
        ...base,
        telegram_bot_url: document.getElementById('product-bot-url').value.trim(),
        name: document.getElementById('product-bot-name').value.trim(),
        description: document.getElementById('product-bot-description').value.trim(),
        known_audience: document.getElementById('product-bot-audience').value.trim(),
        value_proposition: document.getElementById('product-bot-value').value.trim(),
        telegram_search_languages: languages,
      };
      const payload = {
        ...base,
        name: document.getElementById('product-rescan-name').value.trim(),
        description: document.getElementById('product-rescan-description').value.trim(),
      };
      if (searchLanguages.value !== (rescanInitial.telegram_search_languages || []).join(',')) {
        payload.telegram_search_languages = languages;
      }
      const customValue = document.getElementById('product-rescan-value').value.trim();
      const customAudience = document.getElementById('product-rescan-audience').value.trim();
      // If the short brief was updated, let the server infer again from it
      // rather than sending stale automatic suggestions.
      if (customValue !== (rescanInitial.value_proposition || '')) {
        payload.value_proposition = customValue;
      }
      if (customAudience !== (rescanInitial.known_audience || '')) {
        payload.known_audience = customAudience;
      }
      [['product_type', 'product-card-type'], ['problem_or_desire', 'product-card-problem']]
        .forEach(([field, id]) => {
          const value = document.getElementById(id).value.trim();
          if (value !== (rescanInitial[field] || '')) payload[field] = value || null;
        });
      const uses = document.getElementById('product-card-use-cases').value
        .split('\n').map((value) => value.trim()).filter(Boolean);
      if (JSON.stringify(uses) !== JSON.stringify(rescanInitial.use_cases || [])) payload.use_cases = uses;
      return payload;
    };
    const descriptionEdited = payload => payload.description !== (rescanInitial.description || '').trim();
    const needsReview = payload => {
      const product = card.savedProductEvidence?.product;
      if (!activeDraft.impact && (!product || (product.status && product.status !== 'CONFIRMED'))) return false;
      if (!botFields.disabled || (activeDraft.source_status && activeDraft.source_status !== 'SAVED_PRODUCT')) return true;
      if (descriptionEdited(payload) || payload.name !== (rescanInitial.name || '').trim()) return true;
      const alwaysSentOrNonFactual = ['scan_id', 'name', 'description', 'telegram_search_languages', 'change_reason'];
      if (Object.keys(payload).some(key => !alwaysSentOrNonFactual.includes(key))) return true;
      // A prepared analysis can change facts without changing the short description.
      if (!product) return false;
      const facts = activeDraft.analysis || rescanInitial;
      return Object.keys(facts).some(key => {
        if (key === 'telegram_search_languages') return false;
        let saved = product[key];
        if (key === 'known_audience' && !activeDraft.analysis && typeof facts[key] === 'string') {
          saved = Array.isArray(saved) ? saved[0] || product.customer_hypotheses?.[0] || '' : saved || '';
        }
        return JSON.stringify(facts[key]) !== JSON.stringify(saved);
      });
    };
    const renderReview = () => {
      if (!activeDraft || confirm.disabled) return;
      confirm.classList.toggle('hidden', !!reviewed);
      impact.classList.toggle('hidden', !reviewed);
      save.classList.toggle('hidden', !reviewed);
      impact.replaceChildren();
      const replaceBot = t('Save bot and replace link', 'Сохранить бота и заменить ссылку');
      if (!reviewed) {
        confirm.textContent = needsReview(collectProductEdits()) ? t('Review changes', 'Проверить изменения')
          : botFields.disabled ? t('Confirm product details', 'Подтвердить сведения о продукте') : replaceBot;
        return;
      }
      save.textContent = botFields.disabled ? t('Save changes', 'Сохранить изменения') : replaceBot;
      const add = (tag, text) => {
        const node = document.createElement(tag);
        node.textContent = text;
        impact.append(node);
        return node;
      };
      add('strong', t('Before you save', 'Перед сохранением')).id = 'product-impact-heading';
      const current = activeDraft.impact || {};
      const counts = [
        [current.segments, t('Segments', 'Сегменты')],
        [current.communities, t('Communities', 'Сообщества')],
        [current.confirmed_communities, t('Confirmed communities', 'Подтверждённые сообщества')],
      ].filter(([count]) => Number.isInteger(count) && count >= 0);
      if (counts.length) add('p', t('When this draft was prepared', 'На момент подготовки черновика') + ' · '
        + counts.map(([count, label]) => label + ' ' + count).join(' · '));
      if (!botFields.disabled) {
        add('p', t('The bot will replace the current link. The project will stay paused.',
          'Ссылка на бота заменит текущую. Проект останется на паузе.'));
      } else if (descriptionEdited(reviewed)) {
        add('p', t('Partizan will analyse the new description when you save. The audience and value suggestions may change.',
          'При сохранении Partizan заново проанализирует описание. Предложения по аудитории и ценности продукта могут измениться.'));
      }
      if (current.research_ready || current.preview_found) add('p', t(
        'Previous research or suggested placements may become outdated.',
        'Исследование или предложенные площадки могут потерять актуальность.'));
      if (current.active_telegram) add('p', t(
        'If the facts change, the next authorised Telegram search will update the segments and plan. AI charges may apply.',
        'Если сведения изменятся, следующий разрешённый поиск в Telegram обновит сегменты и план. Возможны расходы на модель.'));
      add('p', t('Review previous plans and drafts. You may need to confirm communities again.',
        'Перепроверьте прежние планы и черновики. Возможно, понадобится снова подтвердить площадки.'));
      add('p', t('Your accounts and publication history will be kept.', 'Аккаунты и история публикаций сохранятся.'));
    };
    const resetReview = () => { reviewed = null; renderReview(); };
    rescanForm.addEventListener('input', resetReview);
    rescanForm.addEventListener('change', resetReview);
    window.addEventListener('partizan:languagechange', renderReview);
    rescanForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const projectId = card.dataset.projectId;
      if (!projectId || !activeDraft || confirm.disabled || rescanForm.classList.contains('hidden')) return;
      if (!botFields.disabled && card.savedProductEvidence?.can_correct_telegram_bot !== true) return;
      const payload = collectProductEdits();
      if (payload.scan_id !== activeDraft.scan_id) return;
      rescanError.classList.add('hidden');
      // Only the explicit save button can apply the exact proposal shown above.
      if ((reviewed || needsReview(payload))
          && (event.submitter !== save || JSON.stringify(payload) !== JSON.stringify(reviewed))) {
        reviewed = payload;
        renderReview();
        impact.focus();
        impact.scrollIntoView({block: 'nearest'});
        return;
      }
      const version = draftVersion;
      setBusy(true);
      (reviewed ? save : confirm).textContent = t('Saving…', 'Сохраняем…');
      try {
        await api(
          `/customer/account/projects/${encodeURIComponent(projectId)}/product/confirm`,
          { method: 'POST', body: JSON.stringify(reviewed || payload) },
        );
        if (version !== draftVersion || card.dataset.projectId !== projectId) return;
        card.savedPending = null;
        activeDraft = reviewed = null;
        rescanForm.classList.add('hidden');
        if (payload.telegram_bot_url) {
          changeBot.classList.add('hidden');
          window.dispatchEvent(new CustomEvent('partizan:telegram-bot-updated', {detail: { projectId }}));
        }
        rescanStatus.textContent = 'Saved. Partizan will use the updated product for future research.';
        const current = await api(`/customer/account/projects/${encodeURIComponent(projectId)}/product`);
        if (version !== draftVersion || card.dataset.projectId !== projectId) return;
        card.renderProductSummary(current.product);
        card.renderProjectEvidence(current);
        rescanStart.textContent = card.savedPending ? 'Review prepared clarification' : 'Edit product';
        await refreshProjectLabels();
        await refreshSavedVoices(projectId);
        // The bot update already reloads the workspace and emits a populated
        // ready event. A second empty event discards the fresh project snapshot.
        if (!payload.telegram_bot_url) window.dispatchEvent(new CustomEvent('partizan:workspace-ready'));
      } catch (error) {
        if (version !== draftVersion) return;
        if (!activeDraft) {
          rescanStatus.textContent = t('Saved. Reload the page to see the latest details.',
            'Сохранено. Обновите страницу, чтобы увидеть изменения.');
          return;
        }
        if (/PROJECT_CHANGED|PRODUCT_CHANGED|RESCAN_|PRODUCT_DRAFT/.test(error.message)) {
          card.savedPending = null;
          rescanStart.textContent = 'Edit product';
          rescanError.textContent = t('The project or product changed. Reopen the product card and review the latest details.',
            'Проект или карточка изменились. Снова откройте карточку продукта и проверьте актуальные сведения.');
          rescanError.classList.remove('hidden');
          return;
        }
        if (!botFields.disabled) {
          const message = String(error.message);
          const copy = message.includes('TELEGRAM_BOT_EXPLICIT_FACTS_REQUIRED')
            ? 'Check the bot description, audience and value. Fill in all four product details.'
            : /PROJECT_|PRODUCT_CHANGED|RESCAN_|PRODUCT_DRAFT/.test(message)
              ? 'The project changed. Reopen the product card to check the paused project and its destination.'
              : 'Check the bot link and the product details.';
          rescanError.textContent = window.PartizanLocale?.copy(copy) || copy;
          rescanError.classList.remove('hidden');
          return;
        }
        const needsFact = String(error.message).includes('PRODUCT_FACTS_NOT_INFERABLE');
        rescanError.textContent = needsFact
          ? 'Please add one sentence about your product or who it helps. You can also open optional details.'
          : analysisError(error);
        if (needsFact) document.getElementById('product-rescan-advanced').open = true;
        rescanError.classList.remove('hidden');
      } finally {
        if (version === draftVersion) {
          setBusy(false);
          resetReview();
        }
      }
    });

    document.getElementById('delete-project-button').addEventListener('click', () => {
      const confirm = document.getElementById('project-delete-confirm');
      const name = document.getElementById('project-details-name').textContent;
      document.getElementById('project-delete-confirm-title').textContent = `Delete “${name}”?`;
      confirm.classList.remove('hidden');
      document.getElementById('delete-project-button').classList.add('hidden');
    });
    document.getElementById('project-delete-cancel').addEventListener('click', () => {
      document.getElementById('project-delete-confirm').classList.add('hidden');
      document.getElementById('delete-project-button').classList.remove('hidden');
    });
    document.getElementById('project-delete-confirm-button').addEventListener('click', async (event) => {
      const button = event.currentTarget;
      const projectId = document.getElementById('project-details-card').dataset.projectId;
      if (!projectId) return;
      button.disabled = true;
      button.textContent = 'Deleting…';
      try {
        await api(`/customer/account/projects/${encodeURIComponent(projectId)}`, { method: 'DELETE' });
        const projects = await api('/customer/account/projects');
        if (projects.length) {
          window.location.assign(`/workspace?project=${encodeURIComponent(projects[0].project_id)}`);
        } else {
          window.location.assign('/start');
        }
      } catch (error) {
        button.disabled = false;
        button.textContent = 'Yes, delete project';
        const errorNode = document.getElementById('new-project-error');
        errorNode.textContent = error.message;
        errorNode.classList.remove('hidden');
      }
    });
  };

  const renderProjectDetails = (project) => {
    ensureProjectDetailsCard();
    const card = document.getElementById('project-details-card');
    if (!card || !project) return;
    card.dataset.projectId = String(project.project_id);
    document.getElementById('project-details-name').textContent = project.name || 'Project details';
    document.getElementById('project-details-type').textContent = projectTypeLabel(project);
    document.getElementById('product-card-refresh-source').classList.toggle('hidden', !project.reference_url);
    const link = document.getElementById('project-details-link');
    if (telegramInvite(project.reference_url)) {
      link.textContent = 'Telegram invite link';
    } else if (project.reference_url) {
      link.innerHTML = `<a href="${escapeHtml(project.reference_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(project.reference_url)}</a>`;
    } else {
      link.textContent = 'No link added';
    }
    document.getElementById('project-details-market').textContent = project.market || '—';
    document.getElementById('project-details-goal').textContent = project.goal || '—';
    document.getElementById('project-details-budget').textContent = `$${Number(project.budget_usd || 0).toLocaleString('en-US')}`;
    document.getElementById('project-details-brief').textContent = project.brief || 'No description added.';
    if (card.dataset.rescanLoadedFor !== String(project.project_id)) {
      card.closeProductEditor();
      card.renderProjectEvidence(null);
      card.renderProductSummary(null);
      card.dataset.rescanLoadedFor = String(project.project_id);
      document.getElementById('product-rescan-status').textContent = '';
      void api(`/customer/account/projects/${encodeURIComponent(project.project_id)}/product`)
        .then((result) => {
          if (card.dataset.projectId !== String(project.project_id)) return;
          card.renderSavedVoices(result.voice);
          card.renderProductSummary(result.product);
          card.renderProjectEvidence(result);
          if (card.savedPending) {
            document.getElementById('product-rescan-status').textContent='A prepared clarification is waiting for your review. It has not replaced the saved product.';
            document.getElementById('product-rescan-start').textContent='Review prepared clarification';
          } else document.getElementById('product-rescan-start').textContent='Edit product';
        }).catch(() => {
          const status = document.getElementById('product-voice-status');
          if (status) status.textContent = 'Could not load saved voice';
        });
    }
    document.getElementById('project-delete-confirm').classList.add('hidden');
    document.getElementById('delete-project-button').classList.remove('hidden');
  };

  const refreshProjectLabels = async () => {
    const switcher = document.getElementById('project-switcher');
    if (!switcher) return;
    try {
      const projects = await api('/customer/account/projects');
      const byId = new Map(projects.map((item) => [String(item.project_id), item]));
      Array.from(switcher.options).forEach((option) => {
        const project = byId.get(option.value);
        if (!project) return;
        const label = project.name || `${project.market} · ${project.goal}`;
        option.textContent = label.length > 46 ? `${label.slice(0, 46)}…` : label;
        option.title = `${label} · ${projectTypeLabel(project)}`;
      });
      const selected = byId.get(currentProjectId() || switcher.value);
      if (selected) renderProjectDetails(selected);
    } catch (_) {
      // The core workspace handles authentication; project enhancements can keep their fallback.
    }
  };

  const install = () => {
    const nav = document.getElementById('account-nav');
    const email = document.getElementById('account-email');
    const switcher = document.getElementById('project-switcher');
    if (!nav || !email || !switcher || document.getElementById('new-project-button')) return;

    const button = document.createElement('button');
    button.id = 'new-project-button';
    button.className = 'new-project-button';
    button.type = 'button';
    button.textContent = '+ New project';
    nav.insertBefore(button, email);
    renderModal();
    ensureProjectDetailsCard();
    installRecommendedMoveCta();

    button.addEventListener('click', openModal);
    document.querySelectorAll('[data-close-new-project]').forEach((node) => node.addEventListener('click', closeModal));
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeModal();
    });

    const observer = new MutationObserver(() => refreshProjectLabels());
    observer.observe(switcher, { childList: true });
    refreshProjectLabels();

    document.getElementById('new-project-form').addEventListener('submit', async (event) => {
      event.preventDefault();
      const submit = document.getElementById('new-project-submit');
      const errorNode = document.getElementById('new-project-error');
      submit.disabled = true;
      submit.textContent = 'Creating…';
      errorNode.classList.add('hidden');
      try {
        const result = await api('/customer/account/projects', {
          method: 'POST',
          body: JSON.stringify({
            name: document.getElementById('new-project-name').value.trim(),
            project_type: document.getElementById('new-project-type').value,
            reference_url: normalizeUrl(document.getElementById('new-project-url').value),
            brief: document.getElementById('new-project-brief').value.trim(),
            market: document.getElementById('new-project-market').value.trim(),
            goal: document.getElementById('new-project-goal').value,
            budget_usd: Number(document.getElementById('new-project-budget').value),
          }),
        });
        window.location.assign(`/workspace?project=${encodeURIComponent(result.project_id)}`);
      } catch (error) {
        errorNode.textContent = error.message;
        errorNode.classList.remove('hidden');
        submit.disabled = false;
        submit.textContent = 'Create project →';
      }
    });
  };

  const receiveWorkspace = event => {
    const {projectId,data} = event.detail || {};
    if (projectId === currentProjectId() && data?.project?.project_id === projectId)
      workspaceSnapshot = {projectId,data};
  };
  window.addEventListener('partizan:workspace-snapshot', receiveWorkspace);
  window.addEventListener('partizan:workspace-loading', () => {workspaceSnapshot=null;});
  window.addEventListener('partizan:workspace-ready', event => {
    receiveWorkspace(event); void renderDistributionJourney();
  });
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));

  install();
})();
