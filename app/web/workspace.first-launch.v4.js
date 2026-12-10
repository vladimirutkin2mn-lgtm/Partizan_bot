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
  let projectId, data, channelInfo, productCard, historyEmpty, searchHistoryEmpty, lastHtml, returnProject;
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
  function beforeLaunch() {
    if (!data || projectId !== currentId() || historyEmpty !== true || searchHistoryEmpty !== true || data.channels_state !== 'READY') return false;
    const plan = data.autopilot, period = data.performance?.periods?.['30'];
    if (!['NOT_CONFIGURED', 'RESEARCHING'].includes(plan?.autopilot_status)
        || data.autonomous_spend_confirmed || !period || data.performance.all_time_spent_usd !== 0
        || !Array.isArray(data.channels) || !data.channels.length) return false;
    return plan.paid_customers === 0 && plan.growth_balance?.used_usd === 0
      && plan.growth_balance.reserved_usd === 0 && plan.running_experiments?.length === 0
      && plan.waiting_experiments?.length === 0 && period.publication_count === 0
      && !(period.acquisition?.count > 0) && !['PAUSED','REVOKED','ENABLED'].includes(channelInfo?.automationStatus)
      && data.channels.every(c => c.experiment_count === 0 && c.mode !== 'AUTO');
  }
  function estimate(value) {
    return new Intl.NumberFormat(t('en-US','ru-RU'), {style:'currency', currency:'USD', maximumFractionDigits:2,
      minimumFractionDigits:0}).format(value);
  }
  function telegramSettings(channel) {
    const info = channelInfo;
    const row = (label, value) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
    let account = t('Open Telegram settings to check the connection.', 'Проверьте подключение в настройках Telegram.');
    if (info?.connectionStatus === 'ACTIVE' && !info.accountUnavailable) {
      account = info.username ? authored('@' + info.username.replace(/^@/, '')) :
        info.displayName ? authored(info.displayName) : t('Connected account','Аккаунт подключён');
    } else if (!info?.accountUnavailable && (channel.connected === false || info?.connectionStatus === 'DISCONNECTED')) {
      account = t('No account connected', 'Аккаунт не подключён');
    }
    const policy = info?.automationUnavailable ? null : info?.reviewPolicy;
    const review = policy === 'AUTOMATIC' ? t('Automatic posting', 'Автоматическая отправка') :
      policy === 'REQUIRE_APPROVAL' ? t('Review each message before posting', 'Согласовывать каждое сообщение') :
      t('Check the mode in Telegram settings.', 'Проверьте режим в настройках Telegram.');
    const sender = channel.publisher_mode === 'CLIENT_OWNED' ? account :
      channel.publisher_mode === 'PARTIZAN_MANAGED' ? t('Managed account', 'Аккаунт Partizan') :
      t('You publish manually', 'Вы публикуете вручную');
    const status = info && !info.automationUnavailable && info.automationStatus === 'DISABLED' ?
      row(t('Account permission','Разрешение аккаунта'), t('Posting permission has not been granted.', 'Разрешение на отправку ещё не выдано.')) : '';
    const joins = typeof info?.groupJoins === 'boolean' && !info.automationUnavailable ?
      row(t('Joining groups','Вступление в группы'), info.groupJoins && info.automationStatus === 'ENABLED' ?
        t('Allowed by the account permission','Разрешено аккаунтом') : t('Off','Выключено')) : '';
    const daily = Number.isInteger(info?.dailyLimit) && info.dailyLimit > 0 && !info.automationUnavailable ?
      row(t('Posting limit per 24 hours','Лимит отправок за 24 часа'), String(info.dailyLimit)) : '';
    return `<dl>${row(t('Sender','Отправитель'), sender)}
      ${channel.publisher_mode !== 'CLIENT_OWNED' ? row(t('Connected account','Подключённый аккаунт'), account) : ''}
      ${row(t('Review policy','Согласование'), review)}${status}${daily}${joins}</dl>
      <p>${t('Telegram settings let you choose the sender, set a posting limit and decide whether the account may join groups.',
        'В Telegram можно выбрать отправителя, задать лимит отправок и решить, разрешать ли аккаунту вступать в группы.')}</p>`;
  }
  function launchBudget() {
    const balance = data.autopilot.growth_balance;
    if (!Object.hasOwn(balance, 'launch_limit_usd')) return '';
    const limit = balance.launch_limit_usd;
    if (limit !== null && (!Number.isFinite(limit) || limit < 0)) return '';
    return `<div class="first-launch-budget"><dl><div><dt>${t('Spending limit for this launch','Лимит расходов на запуск')}</dt>
      <dd>${limit === null ? t('Not set','Не установлен') : estimate(limit)}</dd></div>
      ${Number.isFinite(balance.available_usd) ? `<div><dt>${t('Available balance','Доступно на балансе')}</dt><dd>${estimate(balance.available_usd)}</dd></div>` : ''}</dl>
      ${button('limit', limit === null ? t('Set a spending limit','Установить лимит запуска') : t('Edit spending limit','Изменить лимит запуска'))}</div>`;
  }
  const channelsPage = document.querySelector('[data-tab-panel="channels"]');
  const returnButton = document.createElement('button');
  returnButton.type = 'button'; returnButton.className = 'ws-text-link first-launch-return'; returnButton.hidden = true;
  channelsPage?.prepend(returnButton);
  returnButton.addEventListener('click', () => {
    if (returnProject !== currentId()) return;
    returnProject = null;
    window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section:'overview'}}));
    render();
    if (!panel.hidden) panel.querySelector('.first-launch-setup')?.focus();
  });

  function render() {
    const visible = beforeLaunch();
    overview.classList.toggle('workspace-before-launch', visible);
    panel.hidden = !visible;
    returnButton.hidden = !returnProject || returnProject !== currentId();
    returnButton.textContent = visible ? t('← Back to launch setup','← К настройке запуска') : t('← Back to overview','← К обзору');
    if (!visible) { panel.replaceChildren(); lastHtml = null; return; }
    const project = data.project;
    const needsProductReview = project.understanding_confirmed === false;
    const previousStrategy = productCard?.dependent_research_status === 'REFRESH_REQUIRED';
    const opportunity = needsProductReview || previousStrategy ? null : data.preview_opportunity;
    const evidence = (opportunity?.provenance || []).filter(item => webUrl(item.url));
    const target = webUrl(opportunity?.url), confirmed = Boolean(opportunity && evidence.length);
    const destination = target || (confirmed ? webUrl(evidence[0].url) : null);
    const telegram = confirmed && ['t.me','telegram.me','www.t.me','www.telegram.me'].includes(destination?.hostname);
    const channel = telegram ? data.channels.find(c => c.platform === 'TELEGRAM') : null;
    const website = webUrl(project.product_link) || webUrl(project.website_url);
    const direction = needsProductReview || previousStrategy ? null : data.preview_directions?.[0];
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
    const evidenceNotice = needsProductReview ? t('Review the product description to start audience research.',
      'Исследование аудитории начнётся после проверки описания продукта.') :
      previousStrategy ? t('The saved research belongs to an earlier product description.', 'Сохранённое исследование относится к прошлому описанию продукта.') :
      data.preview_research_status === 'UNAVAILABLE' ? t('Public sources were unavailable during the last search.', 'Во время последнего поиска открытые источники были недоступны.') :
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
    if (needsProductReview || previousStrategy) {
      steps = `<h3>${needsProductReview ? t('Review the product brief','Проверьте описание продукта') :
        t('Update the research','Обновите исследование')}</h3>
        <p>${needsProductReview ? t('Check the product details before Partizan researches your audience.',
          'Уточните описание продукта, чтобы Partizan мог искать подходящую аудиторию.') :
          t('The saved product details have changed since the last research.', 'После последнего исследования описание продукта изменилось.')}</p>
        ${button('product', t('Review product details','Посмотреть данные о продукте'), true)}`;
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
        ${channel ? telegramSettings(channel) : ''}
        ${price ? `<dl>${price}</dl>` : ''}
        ${channel || high > 0 ? launchBudget() : ''}
        <div class="first-launch-buttons">${channel ? button('telegram', channel.publisher_mode === 'CLIENT_OWNED' && channelInfo?.connectionStatus === 'ACTIVE' ?
          t('Review Telegram permissions','Проверить разрешения Telegram') : t('Set up Telegram','Настроить Telegram'), true) :
          sourceLink(target || webUrl(evidence[0].url), t('Open opportunity','Открыть площадку'))}
        ${Number.isFinite(high) && high > 0 ? button('budget', t('View budget settings','Посмотреть настройки бюджета')) : ''}
        ${button('strategy', t('View strategy','Посмотреть стратегию'))}</div>`;
    } else {
      const needsInput = project.research_state === 'NEEDS_INPUT', ready = project.research_state === 'READY';
      const retrying = ['UNAVAILABLE','NEEDS_MORE_RESEARCH'].includes(data.preview_research_status);
      const full = !retrying && (project.launch_unlocked || data.autopilot.growth_balance.funded_usd > 0);
      const label = retrying ? t('Continue research','Продолжить поиск') :
        needsInput ? t('Answer the research question','Ответить на вопрос') :
        ready ? t('Open research findings','Посмотреть результаты исследования') :
        full ? t('Open market research','Открыть исследование рынка') : t('Find the first opportunity','Найти первую возможность');
      steps = `<h3>${t('Verify a starting point','Проверить гипотезу')}</h3>
        <p>${t('Review the evidence before choosing an account, enabling posting or funding a paid action.',
          'Сначала изучите источники. После этого можно выбрать аккаунт, разрешить публикации или пополнить баланс для платного действия.')}</p>
        ${opportunity ? button('strategy', t('View strategy','Посмотреть стратегию'), true) :
          button('research', label, true, !nativeAction || nativeAction.disabled)}`;
    }
    const handoff = ['execution-request-card','channel-choice-card'].map(id => document.getElementById(id))
      .find(card => card && !card.classList.contains('hidden'));
    if (handoff && !pendingProduct) {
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
    projectId = null; returnProject = null; data = null; channelInfo = null; productCard = null; historyEmpty = null; searchHistoryEmpty = null; render();
  }
  for (const name of ['partizan:workspace-ready','partizan:workspace-snapshot']) {
    window.addEventListener(name, event => {
      const detail = event.detail;
      if (!detail?.projectId || detail.projectId !== currentId() || detail.data?.project?.project_id !== detail.projectId) return;
      if (projectId && projectId !== detail.projectId) reset();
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
    channelInfo = event.detail; render();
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
  if (nativeAction) new MutationObserver(render).observe(nativeAction, {attributes:true, attributeFilter:['disabled']});
  panel.addEventListener('click', event => {
    const action = event.target.closest('[data-launch-action]')?.dataset.launchAction;
    if (!action || !beforeLaunch()) return;
    if (action === 'next') { panel.querySelector('.first-launch-setup').focus(); return; }
    if (action === 'handoff') { document.getElementById('design-review')?.click(); return; }
    if (action === 'research') { if (nativeAction && !nativeAction.disabled) nativeAction.click(); return; }
    if (action === 'limit') {
      window.dispatchEvent(new CustomEvent('partizan:open-spending-limit', {detail:{projectId}})); return;
    }
    if (action === 'telegram') {
      returnProject = projectId; render();
      const channel = data.channels.find(row => row.platform === 'TELEGRAM');
      const focus = channel?.publisher_mode === 'CLIENT_OWNED' && channelInfo?.connectionStatus === 'ACTIVE' ? 'permissions' : 'account';
      window.dispatchEvent(new CustomEvent('partizan:manage-channel', {detail:{platform:'TELEGRAM',focus}})); return;
    }
    const section = ({product:'project', strategy:'strategy', budget:'settings'})[action];
    if (section) window.dispatchEvent(new CustomEvent('partizan:workspace-navigate', {detail:{section}}));
    if (action === 'budget') {
      const control = document.getElementById('design-budget');
      if (control) { control.open = true; control.querySelector('summary')?.focus(); }
    }
  });
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
  window.dispatchEvent(new CustomEvent('partizan:launch-state-request', {detail:{projectId:currentId()}}));
})();
