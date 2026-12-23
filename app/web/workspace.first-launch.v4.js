(() => {
  const overview = document.querySelector('[data-tab-panel="overview"]');
  const dashboard = document.getElementById('growth-dashboard');
  if (!overview || !dashboard) return;
  const panel = document.createElement('section');
  panel.id = 'workspace-first-launch';
  panel.hidden = true;
  panel.setAttribute('aria-labelledby', 'first-launch-title');
  dashboard.before(panel);
  const nativeAction = document.getElementById('activation-primary');
  let projectId, data, channelInfo, productCard, historyEmpty, searchHistoryEmpty, lastHtml, returnTarget, setupStep;
  const currentId = () => new URLSearchParams(location.search).get('project');
  const t = (en, ru) => document.documentElement.lang === 'ru' ? ru : en;
  const esc = text => String(text ?? '').replace(/[&<>"']/g, char => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;',
  })[char]);
  const authored = value => `<span data-i18n-ignore>${esc(value)}</span>`;
  const guidance = value => authored(window.PartizanLocale?.copy?.(value) || value);
  const webUrl = value => {
    try {
      const url = new URL(value);
      return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url : null;
    } catch { return null; }
  };
  const button = (action, label, primary = false, disabled = false) =>
    `<button type="button" class="${primary ? 'button button-primary' : 'ws-text-link'}" data-launch-action="${action}"${disabled ? ' disabled' : ''}>${label}</button>`;
  const sourceLink = (url, label) => `<a href="${esc(url.href)}" target="_blank" rel="noopener noreferrer">${label} ↗</a>`;
  const setupSteps = ['account', 'funding', 'terms'];
  const storageKey = id => 'partizan-first-launch-step:' + id;
  function savedStep(id) {
    try {
      const value = sessionStorage.getItem(storageKey(id));
      return setupSteps.includes(value) ? value : null;
    } catch { return null; }
  }
  function setStep(value) {
    setupStep = value;
    try {
      if (value) sessionStorage.setItem(storageKey(projectId), value);
      else sessionStorage.removeItem(storageKey(projectId));
    } catch {}
  }
  function telegramChannel() {
    const row = data?.channels?.find(c => c.platform === 'TELEGRAM');
    if (!row || channelInfo?.projectId !== projectId || !channelInfo.channel) return row;
    return channelInfo.channel;
  }
  function beforeLaunch() {
    if (!data || projectId !== currentId() || historyEmpty !== true || searchHistoryEmpty !== true || data.channels_state !== 'READY') return false;
    const plan = data.autopilot, period = data.performance?.periods?.['30'];
    if (!['NOT_CONFIGURED', 'RESEARCHING'].includes(plan?.autopilot_status)
        || data.autonomous_spend_confirmed || !period || data.performance.all_time_spent_usd !== 0
        || !Array.isArray(data.channels) || !data.channels.length) return false;
    return plan.paid_customers === 0 && plan.growth_balance?.used_usd === 0
      && plan.growth_balance.reserved_usd === 0 && plan.running_experiments?.length === 0
      && plan.waiting_experiments?.length === 0 && period.publication_count === 0
      && !(period.acquisition?.count > 0) && !['PAUSED','REVOKED'].includes(channelInfo?.automationStatus)
      && data.channels.every(c => {
        const channel = c.platform === 'TELEGRAM' ? telegramChannel() : c;
        return channel.experiment_count === 0 && channel.mode !== 'AUTO';
      });
  }
  function estimate(value) {
    return new Intl.NumberFormat(t('en-US','ru-RU'), {style:'currency', currency:'USD', maximumFractionDigits:2,
      minimumFractionDigits:0}).format(value);
  }
  const walletAmount = value => Number.isFinite(value)
    ? new Intl.NumberFormat(t('en-US', 'ru-RU'), {
      style:'currency', currency:'USD', maximumFractionDigits:6,
    }).format(value)
    : t('Unavailable', 'Неизвестно');
  const availableForNewActions = balance => Number.isFinite(balance.spendable_usd)
    ? balance.spendable_usd : balance.launch_limit_usd == null ? balance.available_usd : null;
  const balanceFacts = balance => [
    [t('Available balance', 'Доступно на балансе'), walletAmount(balance.available_usd)],
    [t('Spending limit for this launch', 'Лимит расходов на запуск'),
      balance.launch_limit_usd === null ? t('Not set', 'Не установлен') : walletAmount(balance.launch_limit_usd)],
    [t('Available for new actions', 'Доступно для новых действий'), walletAmount(availableForNewActions(balance))],
  ];
  const facts = rows => `<dl class="first-launch-facts">${rows.map(([label, value]) =>
    `<div><dt>${label}</dt><dd>${value}</dd></div>`).join('')}</dl>`;
  const limitEditor = limit => limit === null || Number.isFinite(limit)
    ? button('limit', limit === null ? t('Set a spending limit', 'Установить лимит запуска') :
      t('Edit spending limit', 'Изменить лимит запуска')) : '';
  function editBudget(balance) {
    return `<div class="first-launch-buttons">
      ${limitEditor(balance.launch_limit_usd)}
      ${document.getElementById('overview-fund-button') ?
        button('deposit', t('Add funds', 'Пополнить баланс')) : button('budget', t('Open budget settings', 'Открыть настройки бюджета'))}
    </div>`;
  }
  function telegramTerms(channel) {
    const info = channelInfo;
    const connected = info?.connectionStatus === 'ACTIVE' && !info.accountUnavailable;
    let account = t('Connection needs checking', 'Нужно проверить подключение');
    if (connected) {
      account = info.username ? authored('@' + info.username.replace(/^@/, '')) :
        info.displayName ? authored(info.displayName) : t('Account connected', 'Аккаунт подключён');
    } else if (!info?.accountUnavailable && (channel.connected === false || info?.connectionStatus === 'DISCONNECTED')) {
      account = t('No account connected', 'Аккаунт не подключён');
    }
    const policy = info?.automationUnavailable ? null : info?.reviewPolicy;
    const knownPolicy = ['REQUIRE_APPROVAL', 'AUTOMATIC'].includes(policy);
    const ownAccount = channel.publisher_mode === 'CLIENT_OWNED';
    const review = channel.publisher_mode === 'MANUAL' ? t('You publish manually', 'Вы публикуете вручную') :
      !ownAccount ? t('Mode not verified', 'Режим не проверен') :
      policy === 'AUTOMATIC' ? t('Automatic posting', 'Автоматическая отправка') :
      policy === 'REQUIRE_APPROVAL' ? t('Review each message before posting', 'Согласовывать каждое сообщение') :
      t('Mode not verified', 'Режим не проверен');
    const grantStatus = info?.automationUnavailable ? null : info?.automationStatus;
    const granted = grantStatus === 'ENABLED';
    const grant = granted ? t('Granted', 'Выдано') : grantStatus ?
      t('Not granted', 'Не выдано') : t('Unavailable', 'Неизвестно');
    const accountReady = Boolean(ownAccount && connected && granted && knownPolicy);
    const rows = [
      [ownAccount ? t('Sender', 'Отправитель') : t('Connected account', 'Подключённый аккаунт'), account],
      [t('Review policy', 'Согласование'), review],
      [t('Account permission', 'Разрешение аккаунта'), grant],
      [t('Joining groups', 'Вступление в группы'), granted && typeof info.groupJoins === 'boolean' ?
        (info.groupJoins ? t('Allowed by the account permission', 'Разрешено аккаунтом') : t('Off', 'Выключено')) :
        t('Not confirmed', 'Не подтверждено')],
      [t('Posting limit per 24 hours', 'Лимит отправок за 24 часа'), granted && Number.isInteger(info.dailyLimit) && info.dailyLimit > 0 ?
        String(info.dailyLimit) : t('Not confirmed', 'Не подтверждено')],
    ];
    return {accountReady, connected, ownAccount, rows, policy};
  }
  function launchProgress() {
    const names = [t('Account and mode', 'Аккаунт и режим'), t('Budget', 'Бюджет'), t('Review terms', 'Проверка условий')];
    return `<ol class="first-launch-steps" aria-label="${t('Launch steps', 'Этапы запуска')}">${setupSteps.map((step, index) =>
      `<li>${step === setupStep ? `<span aria-current="step">${names[index]}</span>` : button('step-' + step, names[index])}</li>`).join('')}</ol>`;
  }
  function telegramSetup(channel, requirement) {
    const account = telegramTerms(channel);
    const accountAction = button('telegram', account.connected
      ? account.ownAccount ? t('Review Telegram permissions', 'Проверить разрешения Telegram')
        : t('Choose Telegram sender', 'Выбрать отправителя в Telegram')
      : t('Set up Telegram', 'Настроить Telegram'));
    const balance = data.autopilot.growth_balance;
    const spendable = availableForNewActions(balance);
    const funded = Number.isFinite(spendable) && spendable > 0;
    const ready = account.accountReady && funded && channel.execution_ready === true && !channelInfo?.channelUnavailable;
    if (!setupStep) {
      return `<h3>${t('Prepare the first action', 'Подготовить первый шаг')}</h3>
        <p>${t('Check the sender and posting mode, then review what the project can spend before turning on Telegram.',
          'Проверьте отправителя и режим работы, затем посмотрите доступную сумму перед включением Telegram.')}</p>
        ${requirement ? `<p>${guidance(requirement)}</p>` : ''}
        <ul class="first-launch-checklist"><li>${t('Account and mode', 'Аккаунт и режим')} <strong>${account.accountReady ?
          t('Permission granted', 'Разрешение выдано') : t('Needs review', 'Требует проверки')}</strong></li>
        <li>${t('Available for new actions', 'Доступно для новых действий')} <strong>${walletAmount(spendable)}</strong></li></ul>
        ${button('step-account', t('Set up launch', 'Подготовить запуск'), true)}`;
    }
    const progress = launchProgress();
    if (setupStep === 'account') {
      return `${progress}<h3>${t('Account and mode', 'Аккаунт и режим')}</h3>
        ${facts(account.rows)}
        <div class="first-launch-buttons">${accountAction}
        ${button('step-funding', t('Continue to budget', 'К бюджету'), true)}</div>`;
    }
    if (setupStep === 'funding') {
      return `${progress}<h3>${t('Launch budget', 'Бюджет запуска')}</h3>
        ${facts(balanceFacts(balance))}
        <p>${t('Deposits add funds. The spending limit caps new commitments, including fees. You can set it before turning on Telegram.',
          'Пополнение добавляет средства. Лимит ограничивает новые расходы с комиссиями. Его можно задать до включения Telegram.')}</p>
        ${editBudget(balance)}
        <div class="first-launch-buttons first-launch-next">${button('step-terms', t('Review terms', 'Проверить условия'), true)}</div>`;
    }
    const researchPending = data.project.research_state !== 'READY';
    const reviewNote = account.policy === 'AUTOMATIC' ?
      t('Under the saved permission, eligible messages can be sent automatically in the selected mode.',
        'В выбранном режиме подходящие сообщения могут отправляться автоматически по сохранённому разрешению.') :
      t('Partizan can search and prepare drafts. You confirm each message before it is sent.',
        'Partizan сможет искать площадки и готовить черновики. Вы подтверждаете каждое сообщение до отправки.');
    const blocker = !account.accountReady
      ? t('Check the sender, posting mode and Telegram permission before turning on the channel.',
        'Проверьте отправителя, режим отправки и разрешение Telegram перед включением канала.')
      : !funded ? t('Check the wallet and the remaining room under the launch limit.',
        'Проверьте баланс и остаток лимита расходов.')
      : channel.execution_blocker && !channelInfo?.channelUnavailable ? guidance(channel.execution_blocker)
      : t('Reopen Telegram settings to check whether the channel can be turned on.',
        'Откройте настройки Telegram, чтобы проверить готовность канала к включению.');
    return `${progress}<h3>${t('Review launch terms', 'Проверьте условия запуска')}</h3>
      ${facts([[t('Channel', 'Канал'), 'Telegram'], ...account.rows, ...balanceFacts(balance)])}
      <p>${ready ? reviewNote : blocker}</p>
      ${ready && researchPending ? `<p>${t('Research is still in progress. Turning on Telegram saves your selection for when it is ready.',
        'Исследование ещё идёт. Включение Telegram сохраняет выбор канала до его завершения.')}</p>` : ''}
      <div class="first-launch-buttons">${ready ? button('promotion', t('Continue to Telegram switch', 'Перейти к включению Telegram'), true) :
        !account.accountReady || funded ? accountAction : button('step-funding', t('Review budget', 'Проверить бюджет'), true)}
        </div>`;
  }
  const returnButtons = ['channels', 'settings'].map(section => {
    const container = document.querySelector(`[data-tab-panel="${section}"]`);
    const control = document.createElement('button');
    control.type = 'button'; control.className = 'ws-text-link first-launch-return'; control.hidden = true;
    container?.prepend(control);
    control.addEventListener('click', () => {
      if (returnTarget?.projectId !== currentId() || returnTarget.section !== section) return;
      returnTarget = null;
      window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section:'overview'}}));
      render();
      if (!panel.hidden) panel.querySelector('.first-launch-setup')?.focus();
    });
    return {section, control};
  });

  function render() {
    const visible = beforeLaunch();
    overview.classList.toggle('workspace-before-launch', visible);
    panel.hidden = !visible;
    for (const {section, control} of returnButtons) {
      control.hidden = returnTarget?.projectId !== currentId() || returnTarget.section !== section;
      control.textContent = visible ? t('← Back to launch setup','← К настройке запуска') : t('← Back to overview','← К обзору');
    }
    if (!visible) { panel.replaceChildren(); lastHtml = null; return; }
    const project = data.project;
    const needsProductReview = project.understanding_confirmed === false;
    // The paid/full research marker can stay stale after a successful free search.
    // Never show a lead from another product revision, or dispatch its old action.
    const needsFullRefresh = productCard?.dependent_research_status === 'REFRESH_REQUIRED';
    const revision = productCard?.product_revision_id;
    const currentPreview = Boolean(revision && revision === data.preview_product_revision_id);
    const previousStrategy = !currentPreview && (needsFullRefresh || Boolean(revision && data.preview_product_revision_id));
    const stage = nativeAction?.dataset.previewStage;
    const status = previousStrategy ? 'NOT_RUN' : data.preview_research_status;
    const opportunity = needsProductReview || previousStrategy || stage ? null : data.preview_opportunity;
    const evidence = (opportunity?.provenance || []).filter(item => webUrl(item.url));
    const target = webUrl(opportunity?.url), confirmed = Boolean(opportunity && evidence.length);
    const destination = target || (confirmed ? webUrl(evidence[0].url) : null);
    const telegram = confirmed && ['t.me','telegram.me','www.t.me','www.telegram.me'].includes(destination?.hostname);
    const channel = telegram ? telegramChannel() : null;
    const website = webUrl(project.product_link) || webUrl(project.website_url);
    const direction = needsProductReview || previousStrategy || stage ? null : data.preview_directions?.[0];
    const reviewed = productCard?.product?.status === 'CONFIRMED' && !/^Promoted asset:/i.test(productCard.product.description || '');
    const description = (reviewed && productCard.product.description) || project.brief;
    const projectBrief = `<details class="first-launch-brief"><summary>${t('Product brief','Описание продукта')}</summary>
      ${description ? `<p>${authored(description)}</p>` : ''}
      ${website ? sourceLink(website, authored(website.hostname)) : ''}
      ${button('product', t('Open product brief','Открыть описание продукта'))}</details>`;
    const sourceCards = evidence.map(item => `<div>${sourceLink(webUrl(item.url), authored(item.title || webUrl(item.url).hostname))}
      ${item.snippet ? `<blockquote>${authored(item.snippet)}</blockquote>` : ''}</div>`).join('');
    const readerPath = channel && website ? `<div class="first-launch-path"><h4>${t('How someone could reach the product','Как читатель может перейти к продукту')}</h4>
      <p>${t('After reading a reply, someone can open the sender’s profile. A link there could take them to',
        'Прочитав ответ, человек может открыть профиль отправителя. Если добавить туда ссылку, он сможет перейти на')} ${authored(website.hostname)}.</p></div>` : '';
    const pendingProduct = needsProductReview || previousStrategy;
    const canRefresh = previousStrategy && productCard?.product?.status === 'CONFIRMED'
      && !data.preview_opportunity && !project.launch_unlocked && data.autopilot.growth_balance.funded_usd === 0
      && project.research_state === 'NOT_STARTED' && nativeAction?.hasAttribute('data-free-preview');
    const evidenceNotice = needsProductReview ? t('Review the product description to start audience research.',
      'Исследование аудитории начнётся после проверки описания продукта.') :
      stage ? t('You can return to this project later to see the result.', 'За результатом можно вернуться в этот проект позже.') :
      previousStrategy ? t('The saved research belongs to an earlier product description.', 'Сохранённое исследование относится к прошлому описанию продукта.') :
      status === 'NEEDS_MORE_RESEARCH' ? t('Search complete. No suitable public source was confirmed.', 'Поиск завершён. Подходящих открытых площадок не найдено.') :
      status === 'UNAVAILABLE' ? t('Public sources were unavailable during the last search.', 'Во время последнего поиска открытые источники были недоступны.') :
      t('Research has yet to confirm a specific opportunity.', 'Поиск пока не подтвердил конкретную возможность.');
    const proof = confirmed ? `<span class="first-launch-kicker">${t('Research evidence','Результат исследования')}</span>
      <h3>${authored(opportunity.title)}</h3><p>${authored(opportunity.rationale)}</p>
      <div class="first-launch-sources">${sourceCards}</div>
      <h4>${t('Suggested action','Что попробовать')}</h4><p>${guidance(opportunity.recommended_action)}</p>${readerPath}
      ${opportunity.signal_to_watch ? `<h4>${t('What to measure','Как оценить результат')}</h4><p>${guidance(opportunity.signal_to_watch)}</p>` : ''}` :
      `<span class="first-launch-kicker">${pendingProduct ? t('Research','Исследование') : t('Starting hypothesis','Стартовая гипотеза')}</span>
      <h3>${direction?.name ? authored(direction.name) : t('Find the first audience','Где искать первую аудиторию')}</h3>
      <p>${direction?.rationale ? authored(direction.rationale) : t('Research starts with your product brief and checks publicly available sources.',
        'Partizan возьмёт за основу описание продукта и проверит открытые источники.')}</p>
      <p>${evidenceNotice}</p>`;
    let steps;
    if (!needsProductReview && stage) {
      const unknown = stage === 'UNKNOWN';
      const statusText = stage === 'AUDIENCE' ? t('Preparing audience segments', 'Формируем сегменты аудитории') :
        stage === 'SEARCH' ? t('Searching public sources', 'Ищем площадки в открытых источниках') :
        stage === 'STARTING' ? t('Starting the search', 'Запускаем поиск') :
        unknown ? t('Search status unavailable', 'Статус поиска недоступен') :
        t('Checking search status', 'Проверяем статус поиска');
      steps = `<div role="status"><h3>${statusText}</h3>
        ${unknown ? `<p>${t('Check the saved state without starting another search.',
          'Проверьте состояние поиска без повторного запуска.')}</p>
          ${button('research', t('Check status','Проверить статус'), true)}` :
        `<progress class="first-launch-progress" aria-label="${statusText}"></progress>
        <p>${t('This can take a few minutes. The result will appear here automatically.',
          'Это может занять несколько минут. Результат появится здесь автоматически.')}</p>`}</div>`;
    } else if (needsProductReview || previousStrategy) {
      steps = `<h3>${needsProductReview ? t('Review the product brief','Проверьте описание продукта') :
        t('Update the research','Обновите исследование')}</h3>
        <p>${needsProductReview ? t('Check the product details before Partizan researches your audience.',
          'Уточните описание продукта, чтобы Partizan мог искать подходящую аудиторию.') :
          t('The saved product details have changed since the last research.', 'После последнего исследования описание продукта изменилось.')}</p>
        ${!needsProductReview && canRefresh
          ? button('research', t('Find the first opportunity', 'Найти первую возможность'), true, nativeAction.disabled)
          : button('product', t('Review product details','Посмотреть данные о продукте'), true)}`;
    } else if (confirmed && channel) {
      steps = telegramSetup(channel, opportunity.execution_requirement);
    } else if (confirmed) {
      const low = opportunity.estimated_cost_min_usd, high = opportunity.estimated_cost_max_usd;
      const price = Number.isFinite(low) && Number.isFinite(high) && low >= 0 && high >= low ?
        `<div><dt>${t('Estimated placement cost','Оценка стоимости размещения')}</dt><dd>${estimate(low)}${low === high ? '' : ' – ' + estimate(high)}</dd></div>` : '';
      const executionModes = {
        RESEARCH_ONLY: t('Research only','Только исследование'),
        MANUAL_HANDOFF: t('Manual action','Действие вручную'),
        OUTREACH_POSSIBLE: t('Outreach opportunity','Можно связаться с площадкой'),
      };
      steps = `${executionModes[opportunity.execution_status] ? `<span class="first-launch-kicker">${executionModes[opportunity.execution_status]}</span>` : ''}
        <h3>${t('Prepare the first action','Подготовить первый шаг')}</h3>
        ${opportunity.execution_requirement ? `<p>${guidance(opportunity.execution_requirement)}</p>` : ''}
        ${price ? `<dl>${price}</dl>` : ''}
        ${high > 0 ? facts(balanceFacts(data.autopilot.growth_balance)) : ''}
        <div class="first-launch-buttons">${sourceLink(destination, t('Open opportunity','Открыть площадку'))}
        ${Number.isFinite(high) && high > 0 ? limitEditor(data.autopilot.growth_balance.launch_limit_usd) +
          button('budget', t('View budget settings','Посмотреть настройки бюджета')) : ''}
        ${button('strategy', t('View strategy','Посмотреть стратегию'))}</div>`;
    } else {
      const needsInput = project.research_state === 'NEEDS_INPUT', ready = project.research_state === 'READY';
      const retrying = ['UNAVAILABLE','NEEDS_MORE_RESEARCH'].includes(status);
      const full = !retrying && (project.launch_unlocked || data.autopilot.growth_balance.funded_usd > 0);
      const label = retrying ? t('Continue research','Продолжить поиск') :
        needsInput ? t('Answer the research question','Ответить на вопрос') :
        ready ? t('Open research findings','Посмотреть результаты исследования') :
        full ? t('Open market research','Открыть исследование рынка') : t('Find the first opportunity','Найти первую возможность');
      steps = `<h3>${retrying ? t('Search again', 'Повторный поиск') : t('Verify a starting point','Проверить гипотезу')}</h3>
        <p>${t('Review the evidence before choosing an account, enabling posting or funding a paid action.',
          'Сначала изучите источники. После этого можно выбрать аккаунт, разрешить публикации или пополнить баланс для платного действия.')}</p>
        ${opportunity ? button('strategy', t('View strategy','Посмотреть стратегию'), true) :
          button('research', label, true, !nativeAction || nativeAction.disabled)}`;
    }
    const handoff = ['execution-request-card','channel-choice-card'].map(id => document.getElementById(id))
      .find(card => card && !card.classList.contains('hidden'));
    if (handoff && !pendingProduct && !stage) {
      steps += `<div class="first-launch-plan">${button('handoff', t('Review the prepared launch plan', 'Посмотреть подготовленный план запуска'))}</div>`;
    }
    const html = `<header class="first-launch-intro"><span class="first-launch-kicker">${t('First launch','Первый запуск')}</span>
      <h2 id="first-launch-title">${confirmed ? (channel ? t('Start with Telegram','Начнём с Telegram') : t('Your first opportunity','Ваша первая возможность')) :
        t('Where to start','С чего начать')}</h2>${projectBrief}
      <div class="first-launch-jump">${button('next', t('Go to next step ↓','Перейти к следующему шагу ↓'))}</div></header>
      <div class="first-launch-grid"><article class="first-launch-evidence">${proof}</article>
      <aside class="first-launch-setup" tabindex="-1">${steps}</aside></div>`;
    if (html !== lastHtml) {
      const expanded = panel.querySelector('details')?.open;
      const focused = document.activeElement?.dataset.launchAction;
      lastHtml = html;
      panel.innerHTML = html;
      if (expanded) panel.querySelector('details').open = true;
      if (focused) panel.querySelector(`[data-launch-action="${focused}"]`)?.focus({preventScroll:true});
    }
  }
  function reset() {
    projectId = null; returnTarget = null; setupStep = null;
    data = null; channelInfo = null; productCard = null; historyEmpty = null; searchHistoryEmpty = null;
    render();
  }
  for (const name of ['partizan:workspace-ready','partizan:workspace-snapshot']) {
    window.addEventListener(name, event => {
      const detail = event.detail;
      if (!detail?.projectId || detail.projectId !== currentId() || detail.data?.project?.project_id !== detail.projectId) return;
      if (projectId && projectId !== detail.projectId) reset();
      if (projectId !== detail.projectId) setupStep = savedStep(detail.projectId);
      projectId = detail.projectId; data = detail.data;
      const card = document.getElementById('project-details-card');
      if (card?.dataset.projectId === projectId && card.dataset.rescanLoadedFor === projectId) productCard = card.savedProductEvidence;
      render();
    });
  }
  window.addEventListener('partizan:workspace-loading', event => {
    if (!event.detail?.refreshing || event.detail.projectId !== projectId) reset();
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.accessLost && event.detail.projectId === projectId) reset();
  });
  window.addEventListener('partizan:product-evidence-ready', event => {
    if (event.detail?.projectId !== currentId()) return;
    productCard = event.detail.data; render();
  });
  const workspace = document.getElementById('workspace');
  if (workspace) new MutationObserver(() => {
    if (projectId && !currentId() && workspace.classList.contains('hidden')) reset();
  }).observe(workspace, {attributes:true, attributeFilter:['class']});
  window.addEventListener('partizan:channel-launch-state', event => {
    if (event.detail?.projectId !== currentId()) return;
    channelInfo = event.detail;
    if (setupStep && projectId === channelInfo.projectId && channelInfo.channel?.mode === 'AUTO') setStep(null);
    render();
  });
  window.addEventListener('partizan:discovery-launch-state', event => {
    if (event.detail?.projectId !== currentId()) return;
    searchHistoryEmpty = event.detail.hasNoSearchHistory; render();
  });
  window.addEventListener('partizan:community-actions-rendered', event => {
    if (event.detail?.projectId !== currentId()) return;
    historyEmpty = event.detail.state === 'ready' && event.detail.actions?.length === 0; render();
  });
  const updateBudget = event => {
    if (event.detail?.projectId !== projectId || projectId !== currentId() || !data || !event.detail.balance) return;
    data = {...data, autopilot:{...data.autopilot, growth_balance:{...data.autopilot.growth_balance, ...event.detail.balance}}};
    render();
  };
  window.addEventListener('partizan:spending-limit-saved', updateBudget);
  window.addEventListener('partizan:spending-limit-read', updateBudget);
  window.addEventListener('partizan:languagechange', render);
  const plans = document.getElementById('design-next-content');
  if (plans) new MutationObserver(render).observe(plans, {childList:true, subtree:true, attributes:true, attributeFilter:['class']});
  if (nativeAction) new MutationObserver(render).observe(nativeAction, {attributes:true, attributeFilter:['disabled','data-preview-stage','data-free-preview']});
  panel.addEventListener('click', event => {
    const action = event.target.closest('[data-launch-action]')?.dataset.launchAction;
    if (!action || !beforeLaunch()) return;
    if (action === 'next') { panel.querySelector('.first-launch-setup').focus(); return; }
    const nextStep = action.startsWith('step-') ? action.slice(5) : null;
    if (setupSteps.includes(nextStep)) {
      setStep(nextStep); render(); panel.querySelector('.first-launch-setup').focus(); return;
    }
    if (action === 'handoff') { document.getElementById('design-review')?.click(); return; }
    if (action === 'research') { if (nativeAction && !nativeAction.disabled) nativeAction.click(); return; }
    if (action === 'limit') {
      window.dispatchEvent(new CustomEvent('partizan:open-spending-limit', {detail:{projectId}})); return;
    }
    if (action === 'telegram' || action === 'promotion') {
      returnTarget = {projectId, section:'channels'}; render();
      const focus = action === 'promotion' ? 'promotion'
        : channelInfo?.connectionStatus === 'ACTIVE' && !channelInfo.accountUnavailable ? 'permissions' : 'account';
      window.dispatchEvent(new CustomEvent('partizan:manage-channel', {detail:{platform:'TELEGRAM',focus}})); return;
    }
    const section = ({product:'project', strategy:'strategy', budget:'settings', deposit:'settings'})[action];
    if (section) {
      if (['settings','project'].includes(section)) {
        returnTarget = {projectId, section:'settings'}; render();
      }
      window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section}}));
    }
    if (action === 'deposit') document.getElementById('overview-fund-button')?.click();
    if (action === 'budget') {
      const control = document.getElementById('design-budget');
      if (control) { control.open = true; control.querySelector('summary')?.focus(); }
    }
  });
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
  window.dispatchEvent(new CustomEvent('partizan:launch-state-request', {detail:{projectId:currentId()}}));
})();
